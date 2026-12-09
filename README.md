# bahmni-monitoring

A status dashboard and local database backups for a Bahmni clinic Mac mini running in Podman.
Built for remote sites with unreliable power and limited internet. Everything runs on the Mac itself,
outside the Podman VM, so it keeps working when the VM is down.

- **Status page** for clinic staff: <http://127.0.0.1:3001/status/clinic>, with a "Clinic System Status"
  shortcut on the Desktop. Each check shows green or red. When something is red, a banner at the top says
  what it means and what to do.
- **macOS notification** when a problem appears (after 2 consecutive failed checks) and when all checks are
  green again.
- **Local database backups** every 6 hours to `~/bahmni-backups`, kept for 7 days.

## How it works

| Piece | What it is | Runs |
|---|---|---|
| [Uptime Kuma](https://github.com/louislam/uptime-kuma) 2.x | Dashboard, history (SQLite, 60 days) | LaunchAgent `org.bahmni.monitoring.kuma`, always on |
| `bin/bahmni-check` | All health checks (Python stdlib only). Pushes results to Kuma push monitors, pins/clears the status-page banner, sends notifications | LaunchAgent `org.bahmni.monitoring.check`, every 60 s |
| `bin/bahmni-backup` | `mysqldump` + `pg_dump` from the containers to `BACKUP_DIR` | LaunchAgent `org.bahmni.monitoring.backup`, hourly; backs up when the newest backup is older than `BACKUP_INTERVAL_HOURS` |
| `bin/kuma-provision.mjs` | Creates Kuma's admin user, settings, monitors and status page from `monitors.json`. Idempotent | `install.sh`, and by the checker for the banner |

Every check runs in the checker, and Kuma only receives the results through push monitors. That gives
every check a plain-language message, and if the checker itself stops, all monitors turn red after
`PUSH_INTERVAL_SECONDS` (180 s).

Configuration comes from `config.env`, which is git-ignored and created by `install.sh` with a generated
admin password and push secret. Database passwords, ports and Kafka settings are read from the clinic's
own `.env` (`CLINIC_DIR`), so they are never copied into this project.

## Checks

| Check | Red when |
|---|---|
| Power supply | `POWER_LOSS_ALERT_COUNT` (3) or more unclean shutdowns in 24 h, from `last` |
| Container engine (Podman) | VM stopped, not responding, stuck starting for over `VM_START_TIMEOUT_MIN` (5) min, or the VM console log shows emergency mode or XFS corruption |
| Clinic services (containers) | A container with restart policy `always`/`unless-stopped` is stopped, unhealthy, or restarted 3+ times in 15 min |
| Disk space | Mac has under `HOST_DISK_MIN_FREE_GB` (20) free, or VM disk is over `VM_DISK_MAX_USED_PCT` (85 %) used |
| Patient database (MySQL), Billing and lab database (PostgreSQL) | `SELECT 1` fails. The message includes the last ERROR/PANIC log line |
| Database sync slots | A `slot.name` from the clinic's `connectors/*.json` is missing, or holds over `SLOT_MAX_LAG_GB` (5) of WAL |
| Change capture (Kafka Connect) | REST API down, a connector from `connectors/*.json` not registered, or a connector/task not RUNNING |
| Sync to central server (MirrorMaker) | Container stopped, authentication errors in the last 10 min, or central server unreachable for `UPSTREAM_OFFLINE_ALERT_HOURS` (24). Shorter outages are shown green with a note, because records queue locally |
| Local database backups | No complete backup newer than `1.5 × BACKUP_INTERVAL_HOURS + 1` hours |
| Bahmni, OpenMRS, Odoo, OpenELIS, Bahmni Lab | HTTP check through the clinic proxy fails |

If the container engine is down, dependent checks are red with "Not available: the container engine is not
running". The banner lists the root cause first. No notifications are sent while the VM is still booting.

## Install / update

```bash
git clone <this repo> ~/bahmni-monitoring
cd ~/bahmni-monitoring
./install.sh          # as the clinic user, not root; needs internet only to download Node/Kuma
```

Re-run `./install.sh` after `git pull` or after editing `monitors.json` / `config.env`. It keeps
`config.env` and Kuma's data. To upgrade Kuma, change `KUMA_VERSION` in `versions.env` and re-run.
`./uninstall.sh` removes the LaunchAgents (`--purge` also removes `runtime/`). Backups are never deleted
by uninstall.

The LaunchAgents run in the clinic user's login session, which is also what lets notifications appear.
The Mac must log in automatically at boot (System Settings → Users & Groups → Automatic login).

Useful commands:

```bash
bin/bahmni-check --print                 # run all checks now and print them (no notifications)
bin/bahmni-backup --now                  # take a backup now
tail -f runtime/logs/check.log           # problems found / resolved
cat runtime/state/status.json            # latest results, including the banner text
```

Admin UI: <http://127.0.0.1:3001/dashboard>, user `admin`, password in `config.env`. The public status
page hides individual check messages (a Kuma design choice), so the banner carries the explanation.
The full message for every check is visible in the admin UI. The public page is cached for up to
5 minutes.

## Automatic repairs

After every check run, `bin/heal.py` repairs the failures below. Each repair needs an exact error signature,
saves or moves aside whatever it changes (it never deletes), and has an attempt limit. When the limit is reached
the problem stays red for support. Repairs are written to `runtime/logs/heal.log`, raise a desktop notification,
and are listed on the status page for 24 hours.

| Failure | Signature | Repair | Limit |
|---|---|---|---|
| PostgreSQL will not start: damaged replication slot file (power cut) | PostgreSQL check red twice, and `PANIC/FATAL: replication slot file "pg_replslot/<slot>/state"` in the last 15 min of its log | Stop Postgres, move `pg_replslot/<slot>` to `<volume>/<slot>.corrupt-<time>` in the VM, start Postgres | 1 per slot / 6h |
| Debezium source task FAILED because its slot is gone | Task trace contains `trying to read change stream starting at` and the connector's `slot.name` is missing from `pg_replication_slots` | Save the offset to `$BACKUP_DIR/sync-offsets/`, stop the connector, delete its offset, resume (Debezium recreates the slot), check the slot is active | 1 per connector / 6h |
| Any other FAILED Kafka Connect task | Task state FAILED | `POST /connectors/<name>/restart?includeTasks=true&onlyFailed=true` | 3 per connector / 6h |
| OpenMRS cannot start: empty `tomcat/conf/web.xml` | OpenMRS check red twice, and `web.xml` has no `</web-app>` | Keep the damaged file as `web.xml.broken`, copy `web.xml` from the container's image, restart | 2 / 6h |

**Sync gaps are not filled automatically.** When a slot is recreated, changes made between the last captured
change (from the saved offset) and the new slot never reach the central server. The "Database sync slots" check
stays red and lists that period until support re-syncs it and runs `bin/bahmni-heal ack-gaps`.

```
bin/bahmni-heal status     # repairs of the last 30 days, open sync gaps, remedies that reached their limit
bin/bahmni-heal dry-run    # run the checks now and show which repairs would run (changes nothing)
bin/bahmni-heal ack-gaps   # after re-syncing, clear the recorded gaps
```

Not repaired automatically: a damaged VM disk (`xfs_repair -L` can throw away data, so see the runbook below).

## Restoring from a backup

Each backup is a folder `~/bahmni-backups/<YYYY-MM-DD_HHMM>/` with a `COMPLETE` marker:
`mysql-all.sql.gz`, `pg-<db>.dump` (custom format) and `pg-globals.sql`.

```bash
B=~/bahmni-backups/<YYYY-MM-DD_HHMM>
gunzip -c $B/mysql-all.sql.gz | podman exec -i -e MYSQL_PWD bahmni-bahmni-mysql-1 mysql -uroot      # MYSQL_PWD from clinic .env
podman exec -i bahmni-bahmni-postgres-1 psql -U postgres < $B/pg-globals.sql
podman exec -i bahmni-bahmni-postgres-1 pg_restore -U postgres -d odoo --clean --if-exists < $B/pg-odoo.dump
```

Stop the application containers first. After a restore, the Debezium replication slots and Kafka Connect
offsets will not match the restored data, so a re-sync with the central server is needed.

## Runbook: "VM disk damaged" (emergency mode / XFS corruption)

**Cause:** a power cut while the VM was writing left its XFS root filesystem inconsistent. On boot,
`/sysroot` fails to mount ("Structure needs cleaning"). The VM drops into the dracut emergency shell,
and `podman machine list` shows "Currently starting" indefinitely. The console log is at
`$TMPDIR/podman/podman-machine-default.log`.

1. Stop everything that is waiting on it:
   `pkill -f 'podman machine start'; pkill -f 'start-at-login.sh'; pkill vfkit`
2. Snapshot the disk first. An APFS clone is instant and uses no space at first:
   ```bash
   D=~/.local/share/containers/podman/machine/applehv
   cp -c $D/podman-machine-default-arm64.raw $D/podman-machine-default-arm64.raw.pre-repair-$(date +%Y%m%d)
   cp $D/efi-bl-podman-machine-default $D/efi-bl-podman-machine-default.pre-repair-$(date +%Y%m%d)
   ```
3. Boot the VM by itself with an interactive serial console:
   ```bash
   /opt/homebrew/opt/podman/libexec/podman/vfkit --cpus 2 --memory 4096 \
     --bootloader efi,variable-store=$D/efi-bl-podman-machine-default \
     --device virtio-blk,path=$D/podman-machine-default-arm64.raw --device virtio-rng \
     --device virtio-serial,pty --restful-uri tcp://localhost:54999 &
   # its log prints "Using PTY (pty path: /dev/ttysNNN)"
   ```
4. Wait about 90 s for "Press Enter for system maintenance", then use `tools/vm-console.py`:
   ```bash
   T=/dev/ttysNNN
   tools/vm-console.py $T 5 ''                                     # root shell
   tools/vm-console.py $T 240 'xfs_repair -n /dev/vda4 > /run/dry.txt 2>&1; echo EXIT=$?'   # dry run
   tools/vm-console.py $T 15 'cat /run/dry.txt'
   tools/vm-console.py $T 280 'xfs_repair -L /dev/vda4 > /run/fix.txt 2>&1; echo EXIT=$?'   # -L only if the log cannot be replayed
   tools/vm-console.py $T 240 'xfs_repair -n /dev/vda4 > /run/dry2.txt 2>&1; echo EXIT=$?'  # must be EXIT=0
   tools/vm-console.py $T 5 'sync; poweroff -f'
   ```
5. `podman machine start`. Start MySQL and Postgres first and read their logs for crash recovery. Then
   take a full dump (`bin/bahmni-backup --now`) as an integrity check before starting the applications.
   Find the files the repair touched with `sudo find / -xdev -inum <inode>` inside the VM, and check
   `/sysroot/lost+found`.
6. Once everything is verified, delete the `.pre-repair-*` clones.

Files the repair damaged can include a Postgres replication slot state file. Postgres then refuses to
start ("has wrong magic number"); the automatic repairs above set the slot aside, recreate it and record
the sync gap.

## Files

```
install.sh / uninstall.sh   setup and removal (LaunchAgents in ~/Library/LaunchAgents)
versions.env                pinned Uptime Kuma and Node versions
config.env.example          all settings with defaults (copied to git-ignored config.env)
monitors.json               check names, groups and staff-facing "what this means" text
bin/bahmni-check            health checks, Kuma push, banner, notifications
bin/heal.py                 automatic repairs, run by bahmni-check after each check run
bin/bahmni-heal             support CLI: repair history, dry run, clear sync gaps
bin/bahmni-backup           database dumps and pruning
bin/kuma-provision.mjs      Kuma setup and banner via its socket.io API
status-page.css             status page styling (only the problem line is red)
bin/run-kuma.sh             starts Kuma (SQLite data in runtime/data)
bin/common.py               config loading, subprocess helpers, push tokens
launchd/                    LaunchAgent template
tools/vm-console.py         serial console helper for the repair runbook
runtime/                    (git-ignored) Kuma install, its database, state, logs
```
