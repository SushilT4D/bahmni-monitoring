"""Shared helpers for bahmni-monitoring: config loading, subprocess with timeouts, state, push tokens.

Python 3.9 standard library only (macOS system python3) - nothing to pip install on a remote site.
"""
import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
RUNTIME_DIR = PROJECT_DIR / "runtime"
STATE_DIR = RUNTIME_DIR / "state"
LOG_DIR = RUNTIME_DIR / "logs"

# Homebrew paths are not on launchd's default PATH.
os.environ["PATH"] = "/opt/homebrew/bin:/usr/local/bin:" + os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")


def parse_env_file(path):
    """Parse a docker-compose style .env file: KEY=VALUE per line, optional surrounding quotes.

    No shell evaluation, so passwords containing $, #, spaces etc. are taken literally.
    """
    result = {}
    p = Path(path)
    if not p.is_file():
        return result
    for raw in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        result[key] = value
    return result


class Config:
    """config.env (this project) layered over the clinic's .env (DB secrets, ports, Kafka settings)."""

    def __init__(self):
        own = parse_env_file(PROJECT_DIR / "config.env")
        if not own:
            own = parse_env_file(PROJECT_DIR / "config.env.example")
        self.own = own
        self.clinic_dir = Path(own.get("CLINIC_DIR") or str(Path.home() / "bahmni-local/clinic"))
        self.clinic = parse_env_file(self.clinic_dir / ".env")

    def get(self, key, default=None):
        if key in self.own and self.own[key] != "":
            return self.own[key]
        if key in self.clinic and self.clinic[key] != "":
            return self.clinic[key]
        return default

    def int(self, key, default):
        try:
            return int(float(self.get(key, default)))
        except (TypeError, ValueError):
            return default

    def float(self, key, default):
        try:
            return float(self.get(key, default))
        except (TypeError, ValueError):
            return default

    @property
    def kuma_url(self):
        """Kuma as seen from this Mac: KUMA_HOST is the address it listens on, so 0.0.0.0 is reached at 127.0.0.1."""
        host = self.get("KUMA_HOST", "127.0.0.1")
        host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
        scheme = "https" if self.get("KUMA_TLS_CERT") else "http"
        return "{}://{}:{}".format(scheme, host, self.get("KUMA_PORT", "3001"))

    def kuma_ssl_context(self):
        """Verifies Kuma's certificate against the clinic CA (KUMA_TLS_CA), which Python does not find on its own."""
        import ssl
        return ssl.create_default_context(cafile=self.get("KUMA_TLS_CA") or None)


# ------------------------------------------------------- clinic databases ----
# MySQL and Postgres run on the Mac (Homebrew formulas pinned in the clinic's sync/versions.env, data and sockets in
# <clinic>/db, LaunchDaemons com.bahmni.mysql and com.bahmni.postgres). Postgres trusts its socket, whose directory
# only the clinic's user can reach; MySQL's root password comes from the clinic's .env.

def db_dir(cfg):
    return Path(cfg.get("DB_DIR") or str(cfg.clinic_dir / "db"))


def db_formula(cfg, key, default):
    pins = parse_env_file(cfg.clinic_dir.parent / "sync" / "versions.env")
    return (pins.get(key) or default).split("#")[0].strip()


def mysql(cfg, sql, timeout=25):
    exe = "/opt/homebrew/opt/{}/bin/mysql".format(db_formula(cfg, "CLINIC_MYSQL_FORMULA", "mysql@8.0"))
    return run([exe, "--socket={}".format(db_dir(cfg) / "mysql.sock"), "-uroot", "-N", "-B", "-e", sql], timeout,
               env={"MYSQL_PWD": cfg.get("MYSQL_ROOT_PASSWORD", "")})


def psql(cfg, sql, db="postgres", timeout=25):
    exe = "/opt/homebrew/opt/{}/bin/psql".format(db_formula(cfg, "CLINIC_POSTGRES_FORMULA", "postgresql@16"))
    return run([exe, "-h", str(db_dir(cfg)), "-U", "postgres", "-d", db, "-X", "-Atc", sql], timeout)


def log_tail(path, max_bytes=200000):
    """The last part of a log file as text; empty when it cannot be read."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - max_bytes))
            return f.read().decode(errors="replace")
    except OSError:
        return ""


def postgres_log(cfg):
    return Path.home() / "Library" / "Logs" / "bahmni-postgres.err"


def push_token(secret, key):
    """Deterministic Kuma push token per monitor; must match bin/kuma-provision.mjs."""
    return hashlib.sha256("{}:{}".format(secret, key).encode()).hexdigest()[:32]


def load_monitors():
    return json.loads((PROJECT_DIR / "monitors.json").read_text())


def run(cmd, timeout=20, env=None, input_text=None):
    """Run a command; never raises. Returns (returncode, stdout, stderr). rc 124 = timeout, 127 = missing."""
    full_env = None
    if env:
        full_env = dict(os.environ)
        full_env.update(env)
    try:
        cp = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, env=full_env, input=input_text
        )
        return cp.returncode, cp.stdout, cp.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timed out after {}s".format(timeout)
    except FileNotFoundError as e:
        return 127, "", str(e)


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def save_json(path, data):
    """Atomic write (temp file + rename) so a power cut never leaves a half-written state file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
    os.replace(str(tmp), str(path))


def log(name, msg):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    line = "{} {}\n".format(time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    with open(LOG_DIR / (name + ".log"), "a") as f:
        f.write(line)
