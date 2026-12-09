"""Automatic repairs for failures seen on clinic Macs after power cuts.

Called by bahmni-check after every run, under the same lock. Each remedy:
  - acts only on a precise signature (an exact error message plus confirming state), never on "something is red";
  - saves or moves aside whatever it changes, never deletes;
  - is rate-limited, so a remedy that does not work is not repeated in a loop: the problem stays red for support;
  - is logged to runtime/logs/heal.log, raises a desktop notification, and is listed on the status page for 24h.

Remedies:
  pg_slot_file    PostgreSQL will not start: "replication slot file pg_replslot/<slot>/state" is corrupt
                  (power cut while it was being written). The slot directory is moved out of PGDATA into the
                  volume root and Postgres is started again. The slot is lost; the next remedy recreates it.
  missing_slot    A Debezium PostgreSQL source task FAILED because its stored offset points into a slot that
                  no longer exists. The offset is saved to BACKUP_DIR, the connector is stopped, its offset
                  deleted and the connector resumed, so Debezium creates the slot again. The time between the
                  last captured change and the new slot is recorded as a sync gap (shown red until support
                  re-syncs it and runs `bahmni-heal ack-gaps`). The gap is NOT filled automatically.
  connector_task  Any other FAILED Kafka Connect task: restart only the failed tasks (at most 3 times in 6h).
  openmrs_webxml  OpenMRS cannot start because tomcat/conf/web.xml is empty (bahmni_startup.sh rewrites it on
                  every start; a power cut in the middle leaves 0 bytes). Restored from the image, then restart.
"""
import json
import re
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

from common import STATE_DIR, log, run

HEAL_WINDOW_S = 6 * 3600
SHOW_FOR_S = 24 * 3600
SLOT_NAME = r"[A-Za-z0-9_]+"  # also guards the shell command that moves the slot directory
SLOT_FILE_RE = re.compile(r'(?:PANIC|FATAL):.*replication slot file "pg_replslot/(' + SLOT_NAME + r')/state"')
MISSING_SLOT_SIG = "trying to read change stream starting at"
WEBXML = "/usr/local/tomcat/conf/web.xml"


class Action:
    def __init__(self, key, target, summary):
        self.key, self.target, self.summary = key, target, summary
        self.steps = []
        self.ok = None

    def step(self, text):
        self.steps.append(text)
        log("heal", "{} {}: {}".format(self.key, self.target, text))

    def as_dict(self, now):
        return {"key": self.key, "target": self.target, "summary": self.summary, "ok": self.ok,
                "steps": self.steps, "at": now}


def allowed(state, key, max_runs, window=HEAL_WINDOW_S):
    hist = [t for t in state.get("heal_runs", {}).get(key, []) if time.time() - t < window]
    return len(hist) < max_runs


def remember_run(state, key):
    runs = state.setdefault("heal_runs", {})
    runs[key] = [t for t in runs.get(key, []) if time.time() - t < HEAL_WINDOW_S] + [time.time()]


def connect_url(cfg):
    return (cfg.get("LOCAL_CONNECT_URL") or cfg.get("KAFKA_CONNECT_URL") or "http://localhost:8083").rstrip("/")


def http(method, url, timeout=20):
    """Returns (code, parsed JSON or text). Never raises."""
    req = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode(errors="replace")
            code = r.status
    except urllib.error.HTTPError as e:
        body, code = e.read().decode(errors="replace"), e.code
    except Exception as e:  # noqa: BLE001
        return 0, str(e)
    try:
        return code, json.loads(body, strict=False) if body else None
    except ValueError:
        return code, body


def wait_for(fn, timeout, every=3):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(every)
    return None


# ------------------------------------------------------------ pg_slot_file ----

def plan_pg_slot_file(ctx, results):
    r = results.get("db_postgres")
    if not r or r.status != "down" or r.dependent:
        return []
    name = ctx.cfg.get("POSTGRES_CONTAINER", "bahmni-bahmni-postgres-1")
    _, out, err = run(["podman", "logs", "--since", "15m", name], 20)
    slots = sorted({m.group(1) for m in SLOT_FILE_RE.finditer(out + err)})
    return [("pg_slot_file", s) for s in slots]


def do_pg_slot_file(ctx, slot, act):
    name = ctx.cfg.get("POSTGRES_CONTAINER", "bahmni-bahmni-postgres-1")
    rc, out, _ = run(["podman", "inspect", name, "--format",
                      '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql/data"}}{{.Name}}{{end}}{{end}}'], 20)
    vol = out.strip()
    if rc != 0 or not vol:
        act.step("cannot find the PostgreSQL data volume; giving up")
        return False
    rc, out, _ = run(["podman", "volume", "inspect", vol, "--format", "{{.Mountpoint}}"], 20)
    data = out.strip()
    if rc != 0 or not data.endswith("/_data"):
        act.step("unexpected volume mountpoint {!r}; giving up".format(data))
        return False
    src = "{}/pg_replslot/{}".format(data, slot)
    dst = "{}/{}.corrupt-{}".format(data[:-len("/_data")], slot, datetime.now().strftime("%Y%m%d-%H%M%S"))
    run(["podman", "stop", "-t", "10", name], 60)
    act.step("stopped {}".format(name))
    rc, out, err = run(["podman", "machine", "ssh", "sudo test -d {0} && sudo mv -n {0} {1} && echo moved".format(src, dst)], 60)
    if "moved" not in out:
        act.step("slot directory not moved ({}); starting PostgreSQL again".format((err or out).strip()[:200] or "not found"))
        run(["podman", "start", name], 60)
        return False
    act.step("moved the damaged slot out of PGDATA to {} (VM path, kept for support)".format(dst))
    run(["podman", "start", name], 60)
    good = wait_for(lambda: psql_ok(ctx), 120)
    act.step("PostgreSQL {}".format("is accepting connections again" if good else "did not come back within 2 minutes"))
    return bool(good)


def psql_ok(ctx):
    name = ctx.cfg.get("POSTGRES_CONTAINER", "bahmni-bahmni-postgres-1")
    rc, out, _ = run(["podman", "exec", name, "psql", "-U", ctx.cfg.get("POSTGRES_SUPERUSER", "postgres"),
                      "-Atc", "SELECT 1"], 15)
    return rc == 0 and out.strip() == "1"


# ------------------------------------------------------------ missing_slot ----

def connector_status(cfg):
    code, data = http("GET", connect_url(cfg) + "/connectors?expand=status")
    return data if code == 200 and isinstance(data, dict) else None


def current_slots(ctx):
    name = ctx.cfg.get("POSTGRES_CONTAINER", "bahmni-bahmni-postgres-1")
    rc, out, _ = run(["podman", "exec", name, "psql", "-U", ctx.cfg.get("POSTGRES_SUPERUSER", "postgres"),
                      "-Atc", "SELECT slot_name || '|' || CASE WHEN active THEN 't' ELSE 'f' END FROM pg_replication_slots"], 20)
    if rc != 0:
        return None
    return dict(l.split("|", 1) for l in out.split() if "|" in l)


def failed_tasks(info):
    return [t for t in ((info or {}).get("status") or {}).get("tasks") or [] if t.get("state") == "FAILED"]


def plan_missing_slot(ctx, status, pg_connectors):
    if not ctx.pg_ok or status is None:
        return []
    slots = current_slots(ctx)
    if slots is None:
        return []
    plans = []
    for c in pg_connectors:
        if c["slot"] in slots or c["name"] not in status:
            continue
        if any(MISSING_SLOT_SIG in (t.get("trace") or "") for t in failed_tasks(status[c["name"]])):
            plans.append(("missing_slot", c["name"]))
    return plans


def do_missing_slot(ctx, cname, slot, act, state):
    base = "{}/connectors/{}".format(connect_url(ctx.cfg), cname)
    code, offsets = http("GET", base + "/offsets")
    if code != 200:
        act.step("cannot read the stored offset (HTTP {}); giving up".format(code))
        return False
    backup_dir = Path(ctx.cfg.get("BACKUP_DIR", str(Path.home() / "bahmni-backups"))) / "sync-offsets"
    backup_dir.mkdir(parents=True, exist_ok=True)
    saved = backup_dir / "{}-{}.json".format(cname, datetime.now().strftime("%Y%m%d-%H%M%S"))
    saved.write_text(json.dumps(offsets, indent=2))
    act.step("saved the old offset to {}".format(saved))
    last_change = None
    for o in (offsets or {}).get("offsets") or []:
        ts = (o.get("offset") or {}).get("ts_usec")
        if ts:
            last_change = max(last_change or 0, ts / 1e6)

    code, _ = http("PUT", base + "/stop")
    stopped = code in (200, 202, 204) and wait_for(
        lambda: (http("GET", base + "/status")[1] or {}).get("connector", {}).get("state") == "STOPPED", 90)
    if not stopped:
        act.step("connector did not stop (HTTP {}); resuming and giving up".format(code))
        http("PUT", base + "/resume")
        return False
    act.step("connector stopped")
    code, body = http("DELETE", base + "/offsets", timeout=60)
    if code != 200:
        act.step("deleting the offset failed (HTTP {}: {}); resuming and giving up".format(code, str(body)[:200]))
        http("PUT", base + "/resume")
        return False
    act.step("offset deleted")
    http("PUT", base + "/resume")
    created = wait_for(lambda: (current_slots(ctx) or {}).get(slot) == "t", 120)
    running = (http("GET", base + "/status")[1] or {})
    tasks_ok = running.get("tasks") and all(t.get("state") == "RUNNING" for t in running["tasks"])
    act.step("slot {} {}; tasks {}".format(slot, "recreated and active" if created else "NOT recreated",
                                           "running" if tasks_ok else "not running"))
    if created:
        state.setdefault("sync_gaps", []).append({
            "connector": cname, "slot": slot, "from": last_change, "to": time.time(),
            "offset_backup": str(saved)})
    return bool(created and tasks_ok)


# ---------------------------------------------------------- connector_task ----

def plan_connector_tasks(status, exclude):
    if status is None:
        return []
    plans = []
    for cname, info in sorted(status.items()):
        if cname in exclude:
            continue
        cstate = ((info.get("status") or {}).get("connector") or {}).get("state")
        if failed_tasks(info) or cstate == "FAILED":
            if not any(MISSING_SLOT_SIG in (t.get("trace") or "") for t in failed_tasks(info)):
                plans.append(("connector_task", cname))
    return plans


def do_connector_task(ctx, cname, act):
    base = "{}/connectors/{}".format(connect_url(ctx.cfg), cname)
    info = http("GET", base + "/status")[1] or {}
    for t in failed_tasks(info):
        act.step("task {} failed: {}".format(t.get("id"), (t.get("trace") or "").strip().splitlines()[0][:200]
                                             if t.get("trace") else "no trace"))
    code, _ = http("POST", base + "/restart?includeTasks=true&onlyFailed=true")
    act.step("restart requested (HTTP {})".format(code))

    def settled():
        s = http("GET", base + "/status")[1] or {}
        ts = s.get("tasks") or []
        return ts and all(t.get("state") == "RUNNING" for t in ts) and s.get("connector", {}).get("state") == "RUNNING"
    time.sleep(10)  # a task can report RUNNING briefly before failing again
    good = wait_for(settled, 60)
    act.step("running again" if good else "still not running")
    return bool(good)


# ---------------------------------------------------------- openmrs_webxml ----

def plan_openmrs_webxml(ctx, results):
    r = results.get("app_openmrs")
    name = ctx.cfg.get("OPENMRS_CONTAINER", "bahmni-openmrs-1")
    if not r or r.status != "down" or (ctx.containers.get(name) or {}).get("state") != "running":
        return []
    rc, out, _ = run(["podman", "exec", name, "sh", "-c", "wc -c < {0}; tail -c 200 {0}".format(WEBXML)], 20)
    if rc == 0 and "</web-app>" not in out:
        return [("openmrs_webxml", name)]
    return []


def do_openmrs_webxml(ctx, name, act):
    rc, image, _ = run(["podman", "inspect", name, "--format", "{{.ImageName}}"], 20)
    image = image.strip()
    tmp = STATE_DIR / "web.xml.from-image"
    rc, out, err = run(["podman", "run", "--rm", "--entrypoint", "cat", image, WEBXML], 120)
    if rc != 0 or "</web-app>" not in out:
        act.step("could not read a good web.xml from image {} ({})".format(image, err.strip()[:200]))
        return False
    tmp.write_text(out)
    run(["podman", "exec", name, "cp", WEBXML, WEBXML + ".broken"], 20)
    rc, _, err = run(["podman", "cp", str(tmp), "{}:{}".format(name, WEBXML)], 30)
    if rc != 0:
        act.step("copy into the container failed: {}".format(err.strip()[:200]))
        return False
    act.step("restored {} from image {} (damaged copy kept as web.xml.broken)".format(WEBXML, image))
    rc, _, _ = run(["podman", "restart", name], 180)
    act.step("OpenMRS restarted" if rc == 0 else "restart failed")
    return rc == 0


# ------------------------------------------------------------------ driver ----

LIMITS = {"pg_slot_file": 1, "missing_slot": 1, "connector_task": 3, "openmrs_webxml": 2}
SUMMARIES = {
    "pg_slot_file": "PostgreSQL could not start because sync slot {} was damaged; the slot was set aside and "
                    "PostgreSQL restarted.",
    "missing_slot": "Billing/lab sync ({}) had lost its slot; the slot was recreated and sync resumed.",
    "connector_task": "Sync connector {} had stopped with an error and was restarted.",
    "openmrs_webxml": "OpenMRS could not start because a settings file was empty; it was restored and OpenMRS "
                      "restarted.",
}


def plan(ctx, results, clinic_connectors):
    pg = [c for c in clinic_connectors if c["slot"] and "postgres" in c["class"].lower()]
    status = connector_status(ctx.cfg) if ctx.vm_ok else None
    plans = plan_pg_slot_file(ctx, results) + plan_openmrs_webxml(ctx, results)
    slot_plans = plan_missing_slot(ctx, status, pg)
    plans += slot_plans + plan_connector_tasks(status, {t for _, t in slot_plans})
    return plans, {c["name"]: c["slot"] for c in pg}


def heal(ctx, results, clinic_connectors, confirmed, dry_run=False):
    """Run every applicable remedy once. Returns the list of action dicts performed (or planned, if dry_run)."""
    state = ctx.state
    if ctx.vm_booting or not ctx.vm_ok:
        return []
    plans, slot_of = plan(ctx, results, clinic_connectors)
    # Wait for the problem to be confirmed (2 consecutive runs) except for connector failures,
    # which are not app-visible checks of their own and carry an exact error.
    gate = {"pg_slot_file": "db_postgres", "openmrs_webxml": "app_openmrs"}
    done = []
    for key, target in plans:
        if key in gate and gate[key] not in confirmed:
            continue
        rk = "{}:{}".format(key, target)
        act = Action(key, target, SUMMARIES[key].format(target))
        if not allowed(state, rk, LIMITS[key]):
            if not state.get("heal_gaveup", {}).get(rk):
                log("heal", "{}: limit of {} attempts in 6h reached; leaving it for support".format(rk, LIMITS[key]))
                state.setdefault("heal_gaveup", {})[rk] = time.time()
            continue
        if dry_run:
            act.step("would run (dry run)")
            done.append(act.as_dict(time.time()))
            continue
        remember_run(state, rk)
        state.get("heal_gaveup", {}).pop(rk, None)
        try:
            if key == "pg_slot_file":
                act.ok = do_pg_slot_file(ctx, target, act)
            elif key == "missing_slot":
                act.ok = do_missing_slot(ctx, target, slot_of[target], act, state)
            elif key == "connector_task":
                act.ok = do_connector_task(ctx, target, act)
            elif key == "openmrs_webxml":
                act.ok = do_openmrs_webxml(ctx, target, act)
        except Exception as e:  # noqa: BLE001 - a broken remedy must not break the checker
            act.step("crashed: {!r}".format(e))
            act.ok = False
        log("heal", "{} {}: {}".format(key, target, "REPAIRED" if act.ok else "NOT REPAIRED"))
        done.append(act.as_dict(time.time()))
    if done and not dry_run:
        hist = [h for h in state.get("heal_history", []) if time.time() - h["at"] < 30 * 86400]
        state["heal_history"] = hist + done
    return done


def recent(state, within=SHOW_FOR_S):
    return [h for h in state.get("heal_history", []) if time.time() - h["at"] < within]


def gap_text(g):
    def fmt(t):
        return datetime.fromtimestamp(t).strftime("%d %b %H:%M") if t else "unknown"
    return "{} {} to {}".format(g["slot"], fmt(g.get("from")), fmt(g.get("to")))

