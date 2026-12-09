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
        return "http://{}:{}".format(self.get("KUMA_HOST", "127.0.0.1"), self.get("KUMA_PORT", "3001"))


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
