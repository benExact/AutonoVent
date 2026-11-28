"""Deploy the Omniprod production checkout on a DigitalOcean Droplet.

The script runs on a Windows PC and talks to the Droplet over SSH. It does not
contain database passwords. Production secrets stay in /etc/omniprod.env.

Run from the repository root:

    python deploy.py
    python deploy.py --dry-run
"""

from __future__ import annotations

import argparse
import base64
import getpass
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_HOST = "165.22.122.31"
DEFAULT_USER = "root"
PROJECT_DIR = "/var/www/omniprod"
BRANCH = "production"
DOMAIN = "omniprod.co.za"
COMPOSE_FILE = "docker-compose.production.yml"
CONTAINER = "omniprod-api"
API_URL = "http://127.0.0.1:8000"
ENV_FILE = "/etc/omniprod.env"
BACKUP_DIR = "/var/backups/omniprod"
LOCK_DIR = "/var/lock/omniprod-deploy"
MIN_FREE_KB = 1024 * 1024
PERSISTENT_DIRS = (
    "/var/lib/omniprod/product-images",
    "/var/lib/omniprod/carousel-images",
    "/var/lib/omniprod/product-specifications",
)
FRONTEND_FILES = (
    "index.html",
    "product.html",
    "products.html",
    "css/styles.css",
    "js/config.js",
    "js/catalogue.js",
    "owner/products.html",
)
COMPOSE_MARKERS = (
    "127.0.0.1:8000",
    "omniprod-api",
    "/etc/omniprod.env",
    "unless-stopped",
    "/var/lib/omniprod/product-images",
    "/var/lib/omniprod/carousel-images",
    "/var/lib/omniprod/product-specifications",
)
HOST_RE = re.compile(r"^[A-Za-z0-9.-]{1,253}$")
USER_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
PATH_RE = re.compile(r"^/[A-Za-z0-9_./-]{1,240}$")
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,80}$")
COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
REVISION_RE = re.compile(r"\b([0-9]{8}_[0-9]{4}|[0-9a-f]{12,40})\b")
SECRET_RE = re.compile(r"(postgres(?:ql)?(?:\+\w+)?://|DATABASE_URL|PASSWORD|SECRET|API_KEY|TOKEN)\b", re.I)


class DeploymentError(Exception):
    """A deployment stage failed and later stages must not run."""

    def __init__(self, stage: str, message: str):
        self.stage = stage
        self.message = message
        super().__init__(f"{stage}: {message}")


@dataclass
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


@dataclass
class Config:
    host: str = DEFAULT_HOST
    user: str = DEFAULT_USER
    identity_file: str = ""
    project_dir: str = PROJECT_DIR
    branch: str = BRANCH
    domain: str = DOMAIN
    compose_file: str = COMPOSE_FILE
    container: str = CONTAINER
    api_url: str = API_URL
    env_file: str = ENV_FILE
    backup_dir: str = BACKUP_DIR
    persistent_dirs: tuple[str, ...] = PERSISTENT_DIRS
    health_attempts: int = 12
    health_delay_seconds: int = 5
    command_timeout: int = 180
    build_timeout: int = 900
    backup_timeout: int = 600

    def validate(self) -> None:
        checks = {
            "host": (self.host, HOST_RE),
            "user": (self.user, USER_RE),
            "project_dir": (self.project_dir, PATH_RE),
            "branch": (self.branch, BRANCH_RE),
            "domain": (self.domain, HOST_RE),
            "compose_file": (self.compose_file, NAME_RE),
            "container": (self.container, NAME_RE),
            "env_file": (self.env_file, PATH_RE),
            "backup_dir": (self.backup_dir, PATH_RE),
        }
        for label, (value, pattern) in checks.items():
            if not pattern.fullmatch(value):
                raise DeploymentError("configuration", f"{label} is not an allowed value.")
        if self.compose_file != COMPOSE_FILE:
            raise DeploymentError("configuration", "The compose file must be docker-compose.production.yml.")
        if not self.api_url.startswith("http://127.0.0.1:8000"):
            raise DeploymentError("configuration", "The API URL must stay on 127.0.0.1:8000.")
        for path in self.persistent_dirs:
            if not PATH_RE.fullmatch(path):
                raise DeploymentError("configuration", f"Persistent path is not allowed: {path}")
        if self.identity_file and not Path(self.identity_file).is_file():
            raise DeploymentError("configuration", "The SSH identity file does not exist.")


@dataclass
class Report:
    host: str
    domain: str
    stages: list[tuple[str, str, str]] = field(default_factory=list)
    previous_commit: str = ""
    new_commit: str = ""
    branch: str = BRANCH
    backup_path: str = ""
    backup_bytes: str = ""
    started: float = field(default_factory=time.monotonic)

    def mark(self, name: str, status: str, detail: str = "") -> None:
        self.stages.append((name, status, detail))

    @property
    def failed(self) -> bool:
        return any(status == "FAILED" for _, status, _ in self.stages)

    @property
    def warned(self) -> bool:
        return any(status == "WARNING" for _, status, _ in self.stages)

    def overall(self) -> str:
        if self.failed:
            return "DEPLOYMENT FAILED"
        if self.warned:
            return "DEPLOYMENT FINISHED WITH WARNINGS"
        return "DEPLOYMENT SUCCESSFUL"

    def render(self, *, color: bool) -> str:
        elapsed = max(0, int(time.monotonic() - self.started))
        hours, remainder = divmod(elapsed, 3600)
        minutes, seconds = divmod(remainder, 60)
        lines = [
            "================================================",
            "OMNIPROD PRODUCTION DEPLOYMENT",
            "================================================",
            "",
            f"Server: {self.host}",
            f"Domain: {self.domain}",
            "",
            "Git:",
            f"Previous commit: {self.previous_commit or 'not recorded'}",
            f"New commit: {self.new_commit or 'not recorded'}",
            f"Branch: {self.branch}",
            "",
        ]
        for name, status, detail in self.stages:
            suffix = f" — {detail}" if detail else ""
            lines.append(f"{name}: {_paint(status, status, color)}{suffix}")
        lines.extend(
            [
                "",
                f"Overall status: {_paint(self.overall(), 'SUCCESS' if not self.failed and not self.warned else 'FAILED' if self.failed else 'WARNING', color)}",
                f"Deployment duration: {hours:02d}:{minutes:02d}:{seconds:02d}",
            ]
        )
        if self.backup_path:
            lines.extend(["", "Backup location:", f"{self.backup_path} ({self.backup_bytes} bytes)"])
        if self.failed:
            failed = next(name for name, status, _ in self.stages if status == "FAILED")
            lines.extend(["", f"Failed stage: {failed}", "No later stage was started."])
        lines.append("================================================")
        return "\n".join(lines)


def _paint(text: str, kind: str, enabled: bool) -> str:
    if not enabled:
        return text
    colors = {"SUCCESS": "32", "FAILED": "31", "WARNING": "33", "SKIPPED": "36", "PLANNED": "36"}
    code = colors.get(kind, "0")
    return f"\033[{code}m{text}\033[0m"


def redact(text: str) -> str:
    kept: list[str] = []
    for line in text.splitlines():
        kept.append("[redacted]" if SECRET_RE.search(line) else line)
    return "\n".join(kept).strip()


def load_config(path: Path | None, host_override: str | None) -> Config:
    data: dict = {}
    if path is not None:
        if not path.is_file():
            raise DeploymentError("configuration", f"Configuration file was not found: {path}")
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise DeploymentError("configuration", "The configuration file is not valid JSON.") from exc
        if not isinstance(loaded, dict):
            raise DeploymentError("configuration", "The configuration file must contain a JSON object.")
        data.update(loaded)
    env_map = {
        "OMNIPROD_DEPLOY_HOST": "host",
        "OMNIPROD_DEPLOY_USER": "user",
        "OMNIPROD_SSH_IDENTITY": "identity_file",
    }
    for env_name, key in env_map.items():
        if os.environ.get(env_name):
            data[key] = os.environ[env_name]
    if host_override:
        data["host"] = host_override
    allowed = set(Config.__dataclass_fields__)
    selected = {key: value for key, value in data.items() if key in allowed}
    if "persistent_dirs" in selected:
        selected["persistent_dirs"] = tuple(selected["persistent_dirs"])
    config = Config(**selected)
    config.validate()
    return config


def default_config_path() -> Path | None:
    for candidate in (Path("deployment/deploy.local.json"), Path("deploy.local.json")):
        if candidate.is_file():
            return candidate
    return None


def ssh_argv(config: Config, remote_command: str = "true") -> list[str]:
    """Use the same key login as a normal ssh command from this PC."""
    command = [
        "ssh",
        "-o",
        "StrictHostKeyChecking=accept-new",
    ]
    if config.identity_file:
        command.extend(["-o", "IdentitiesOnly=yes", "-i", config.identity_file])
    command.append(f"{config.user}@{config.host}")
    # The server shell receives this whole line. Quote the command so the pipe
    # stays inside bash -lc instead of being split before printf runs.
    command.extend(["bash", "-lc", shlex.quote(remote_command)])
    return command


def remote_command(script: str) -> str:
    """Send a multiline script without using stdin, which SSH needs for the password prompt."""
    payload = base64.b64encode(script.encode()).decode("ascii")
    return f"printf %s {shlex.quote(payload)} | base64 -d | bash -s"


_ASKPASS_SOURCE = """
using System;
class OmniprodAskpass {
    static void Main() {
        string value = Environment.GetEnvironmentVariable("OMNIPROD_SSH_PASSPHRASE");
        Console.Out.Write(value ?? "");
    }
}
"""


class KeyPassphrase:
    """Give OpenSSH the key passphrase without putting it on the command line."""

    def __init__(self, passphrase: str):
        self.passphrase = passphrase
        self.directory = Path(tempfile.mkdtemp(prefix="omniprod-ssh-"))
        executable = self.directory / "askpass.exe"
        source = self.directory / "askpass.cs"
        source.write_text(_ASKPASS_SOURCE, encoding="utf-8")
        compiler = _csharp_compiler()
        if compiler is None:
            shutil.rmtree(self.directory, ignore_errors=True)
            raise DeploymentError("SSH connectivity", "Windows could not prepare the key passphrase prompt.")
        compiled = subprocess.run(
            [str(compiler), "/nologo", "/t:exe", f"/out:{executable}", str(source)],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        source.unlink(missing_ok=True)
        if compiled.returncode != 0 or not executable.is_file():
            shutil.rmtree(self.directory, ignore_errors=True)
            raise DeploymentError("SSH connectivity", "Windows could not prepare the key passphrase prompt.")
        self.executable = executable

    def environ(self) -> dict[str, str]:
        env = os.environ.copy()
        env["OMNIPROD_SSH_PASSPHRASE"] = self.passphrase
        env["SSH_ASKPASS"] = str(self.executable)
        env["SSH_ASKPASS_REQUIRE"] = "force"
        env["DISPLAY"] = "omniprod:0"
        return env

    def hide(self, text: str) -> str:
        if self.passphrase:
            text = text.replace(self.passphrase, "[redacted]")
        return text

    def close(self) -> None:
        self.passphrase = ""
        shutil.rmtree(self.directory, ignore_errors=True)


def _csharp_compiler() -> Path | None:
    windows = os.environ.get("WINDIR", r"C:\Windows")
    for relative in (
        r"Microsoft.NET\Framework64\v4.0.30319\csc.exe",
        r"Microsoft.NET\Framework\v4.0.30319\csc.exe",
    ):
        candidate = Path(windows) / relative
        if candidate.is_file():
            return candidate
    return None


class SshTransport:
    """Log in with the same SSH key a manual ssh command uses on this PC."""

    def __init__(self, config: Config):
        self.config = config
        self._prompt: KeyPassphrase | None = None
        self._ready = False

    def close(self) -> None:
        if self._prompt is not None:
            self._prompt.close()
            self._prompt = None

    def _prepare(self) -> None:
        if self._ready:
            return
        self._ready = True
        print(
            f"Connecting to {self.config.user}@{self.config.host}. "
            "This server accepts an SSH key, not an account password. "
            "Enter the passphrase for that key. Press Enter if the key has no passphrase.",
            flush=True,
        )
        try:
            passphrase = getpass.getpass("SSH key passphrase: ")
        except Exception:
            passphrase = ""
        if passphrase:
            self._prompt = KeyPassphrase(passphrase)

    def run(self, step: str, script: str, timeout: int) -> CommandResult:
        self._prepare()
        print(f"{step}...", flush=True)
        env = self._prompt.environ() if self._prompt is not None else None
        try:
            completed = subprocess.run(
                ssh_argv(self.config, remote_command(script)),
                stdin=None,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE if env is not None else None,
                text=True,
                timeout=max(timeout, 180),
                check=False,
                env=env,
            )
        except subprocess.TimeoutExpired as exc:
            raise DeploymentError(step, f"The remote command timed out after {timeout} seconds.") from exc
        except OSError as exc:
            raise DeploymentError(step, f"SSH could not be started: {exc}") from exc
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
        if self._prompt is not None:
            stdout = self._prompt.hide(stdout)
            stderr = self._prompt.hide(stderr)
        return CommandResult(completed.returncode, stdout, stderr)


def _quote(value: str) -> str:
    return shlex.quote(value)


def _header(config: Config) -> str:
    dirs = " ".join(_quote(path) for path in config.persistent_dirs)
    files = " ".join(_quote(path) for path in FRONTEND_FILES)
    markers = " ".join(_quote(path) for path in COMPOSE_MARKERS)
    return "\n".join(
        [
            "set -euo pipefail",
            f"PROJECT={_quote(config.project_dir)}",
            f"BRANCH={_quote(config.branch)}",
            f"COMPOSE={_quote(config.compose_file)}",
            f"CONTAINER={_quote(config.container)}",
            f"API_URL={_quote(config.api_url)}",
            f"ENV_FILE={_quote(config.env_file)}",
            f"BACKUP_DIR={_quote(config.backup_dir)}",
            f"DOMAIN={_quote(config.domain)}",
            f"LOCK_DIR={_quote(LOCK_DIR)}",
            f"PERSISTENT_DIRS=({dirs})",
            f"FRONTEND_FILES=({files})",
            f"COMPOSE_MARKERS=({markers})",
            f"HEALTH_ATTEMPTS={int(config.health_attempts)}",
            f"HEALTH_DELAY={int(config.health_delay_seconds)}",
            "cd \"$PROJECT\"",
            "server_changes() {",
            "  git status --porcelain -uall | while IFS= read -r line; do",
            "    path=${line#???}",
            "    case \"$path\" in",
            "      docker-compose.production.yml|backend/Dockerfile) ;;",
            "      *) printf '%s\\n' \"$line\" ;;",
            "    esac",
            "  done",
            "}",
            "",
        ]
    )


def script_connect() -> str:
    return "echo OMNIPROD_OK=1\n"


def script_lock(config: Config) -> str:
    return _header(config) + f"""
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  echo OMNIPROD_LOCK=busy
  exit 21
fi
echo $$ > "$LOCK_DIR/owner"
echo OMNIPROD_LOCK=acquired
"""


def script_unlock(config: Config) -> str:
    return _header(config) + """
if [[ -f "$LOCK_DIR/owner" ]]; then
  rm -f "$LOCK_DIR/owner"
fi
rmdir "$LOCK_DIR"
echo OMNIPROD_LOCK=released
"""


def script_preflight(config: Config) -> str:
    return _header(config) + f"""
echo OMNIPROD_PROJECT=ok
if [[ ! -f "$COMPOSE" ]]; then
  echo OMNIPROD_ERROR="Production compose file is missing."
  exit 30
fi
if [[ ! -f "$ENV_FILE" ]]; then
  echo OMNIPROD_ERROR="Production environment file is missing."
  exit 30
fi
python3 - "$COMPOSE" "${{COMPOSE_MARKERS[@]}}" <<'PY'
import pathlib, sys
text = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace")
missing = [item for item in sys.argv[2:] if item not in text]
if missing:
    print("OMNIPROD_ERROR=Compose file is missing required production settings: " + ", ".join(missing))
    sys.exit(30)
print("OMNIPROD_COMPOSE=ok")
PY
current=$(git rev-parse --abbrev-ref HEAD)
echo "OMNIPROD_CURRENT_BRANCH=$current"
if [[ "$current" != "$BRANCH" ]]; then
  echo OMNIPROD_ERROR="The server checkout is not on the production branch."
  exit 41
fi
dirty=$(server_changes)
if [[ -n "$dirty" ]]; then
  echo OMNIPROD_DIRTY=1
  echo "OMNIPROD_ERROR<<EOF"
  echo "The server checkout has uncommitted changes."
  printf '%s\n' "$dirty"
  echo EOF
  exit 40
fi
echo OMNIPROD_DIRTY=0
docker info >/dev/null
docker compose version >/dev/null
echo OMNIPROD_DOCKER=ok
if [[ "$(id -u)" -eq 0 ]]; then
  nginx_state=$(systemctl is-active nginx)
else
  nginx_state=$(sudo -n systemctl is-active nginx)
fi
echo "OMNIPROD_NGINX=$nginx_state"
if [[ "$nginx_state" != "active" ]]; then
  echo OMNIPROD_ERROR="Nginx is not active."
  exit 30
fi
free_kb=$(df -Pk "$PROJECT" | awk 'NR==2 {{print $4}}')
echo "OMNIPROD_FREE_KB=$free_kb"
if [[ "$free_kb" -lt {MIN_FREE_KB} ]]; then
  echo OMNIPROD_ERROR="Not enough free disk space."
  exit 30
fi
for dir in "${{PERSISTENT_DIRS[@]}}"; do
  if [[ ! -d "$dir" ]]; then
    echo "OMNIPROD_ERROR=Persistent storage directory is missing."
    exit 30
  fi
done
echo OMNIPROD_STORAGE=ok
docker exec -w /app "$CONTAINER" python -c 'import os,sys
from sqlalchemy import create_engine, text
url=os.environ.get("DATABASE_URL","")
if not url:
    sys.exit(2)
try:
    engine=create_engine(url)
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
except Exception:
    sys.exit(3)
'
echo OMNIPROD_DATABASE=ok
"""


def script_git(config: Config) -> str:
    return _header(config) + f"""
dirty=$(server_changes)
if [[ -n "$dirty" ]]; then
  echo OMNIPROD_DIRTY=1
  echo "OMNIPROD_ERROR<<EOF"
  echo "The server checkout has uncommitted changes."
  printf '%s\n' "$dirty"
  echo EOF
  exit 40
fi
previous=$(git rev-parse --verify HEAD)
git fetch origin "$BRANCH"
git pull --ff-only origin "$BRANCH"
new=$(git rev-parse --verify HEAD)
echo "OMNIPROD_PREVIOUS=$previous"
echo "OMNIPROD_NEW=$new"
"""


def script_frontend(config: Config) -> str:
    return _header(config) + """
for file in "${FRONTEND_FILES[@]}"; do
  if [[ ! -f "$file" ]]; then
    echo "OMNIPROD_ERROR=A required frontend file is missing after git pull."
    exit 42
  fi
done
if grep -E '127\\.0\\.0\\.1|localhost' js/config.js >/dev/null; then
  echo OMNIPROD_ERROR="js/config.js still points at a local development API."
  exit 42
fi
echo OMNIPROD_FRONTEND=ok
"""


def script_backend(config: Config) -> str:
    return _header(config) + """
docker compose -f "$COMPOSE" up -d --build
policy=$(docker inspect --format '{{.HostConfig.RestartPolicy.Name}}' "$CONTAINER")
ports=$(docker inspect --format '{{json .HostConfig.PortBindings}}' "$CONTAINER")
state=$(docker inspect --format '{{.State.Status}}' "$CONTAINER")
echo "OMNIPROD_RESTART=$policy"
echo "OMNIPROD_PORTS=$ports"
echo "OMNIPROD_STATE=$state"
if [[ "$policy" != "unless-stopped" ]]; then
  echo OMNIPROD_ERROR="The API restart policy is not unless-stopped."
  exit 50
fi
if [[ "$ports" != *127.0.0.1* ]]; then
  echo OMNIPROD_ERROR="The API is not bound to 127.0.0.1."
  exit 50
fi
if [[ "$ports" == *0.0.0.0* || "$ports" == *'"HostIp":""'* ]]; then
  echo OMNIPROD_ERROR="The API is published beyond 127.0.0.1."
  exit 50
fi
ready=0
for _ in $(seq 1 "$HEALTH_ATTEMPTS"); do
  if curl -fsS "$API_URL/api/v1/health" >/dev/null; then
    ready=1
    break
  fi
  sleep "$HEALTH_DELAY"
done
if [[ "$ready" != "1" ]]; then
  echo OMNIPROD_ERROR="The API did not become healthy."
  docker logs --tail 80 "$CONTAINER" >&2 || true
  exit 51
fi
echo OMNIPROD_BACKEND=ok
"""


def script_backup(config: Config) -> str:
    return _header(config) + r"""
mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"
stamp=$(date -u +%Y%m%dT%H%M%SZ)
target="$BACKUP_DIR/omniprod-$stamp.dump"
if [[ -e "$target" ]]; then
  echo OMNIPROD_ERROR="A backup with this timestamp already exists."
  exit 60
fi
python3 - "$ENV_FILE" "$target" "$BACKUP_DIR" <<'PY'
import os, re, shutil, stat, subprocess, sys
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

env_file, target, backup_dir = sys.argv[1:]
values = {}
for raw in Path(env_file).read_text(encoding="utf-8").splitlines():
    line = raw.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    if line.startswith("export "):
        line = line[7:]
    key, value = line.split("=", 1)
    values[key.strip()] = value.strip().strip("'").strip('"')
url = values.get("DATABASE_URL", "")
url = re.sub(r"^postgres(ql)?\+\w+://", "postgresql://", url)
parsed = urlparse(url)
user = unquote(parsed.username or "")
password = unquote(parsed.password or "")
host = parsed.hostname or ""
port = str(parsed.port or 5432)
database = parsed.path.lstrip("/")
sslmode = parse_qs(parsed.query).get("sslmode", ["require"])[0]
if not user or not password or not host or not database:
    print("OMNIPROD_ERROR=DATABASE_URL could not be used for a backup.")
    sys.exit(60)

def pgpass(text: str) -> str:
    return text.replace("\\", "\\\\").replace(":", "\\:")

secret = Path(backup_dir) / f".pgpass-{os.getpid()}"
secret.write_text(f"{pgpass(host)}:{port}:{pgpass(database)}:{pgpass(user)}:{pgpass(password)}\n", encoding="utf-8")
secret.chmod(stat.S_IRUSR | stat.S_IWUSR)
env = os.environ.copy()
env["PGPASSFILE"] = str(secret)
env["PGSSLMODE"] = sslmode
filename = Path(target).name
dump = None
listing = None
try:
    version = subprocess.run(["pg_dump", "--version"], capture_output=True, text=True)
    use_host = version.returncode == 0 and re.search(r"\b16\b", version.stdout)
    if use_host:
        dump = subprocess.run(
            ["pg_dump", "-Fc", "--no-password", "-h", host, "-p", port, "-U", user, "-d", database, "-f", target],
            env=env, capture_output=True, text=True,
        )
        listing = subprocess.run(["pg_restore", "--list", target], capture_output=True, text=True)
    else:
        if shutil.which("docker") is None:
            print("OMNIPROD_ERROR=PostgreSQL 16 client tools are missing. Install postgresql-client-16 or Docker.")
            sys.exit(60)
        dump = subprocess.run(
            ["docker", "run", "--rm", "--network", "host", "-e", "PGPASSFILE=/tmp/pgpass", "-e", f"PGSSLMODE={sslmode}",
             "-v", f"{secret}:/tmp/pgpass:ro", "-v", f"{backup_dir}:/backup", "--entrypoint", "pg_dump", "postgres:16",
             "-Fc", "--no-password", "-h", host, "-p", port, "-U", user, "-d", database, "-f", f"/backup/{filename}"],
            capture_output=True, text=True,
        )
        listing = subprocess.run(
            ["docker", "run", "--rm", "-v", f"{backup_dir}:/backup", "--entrypoint", "pg_restore", "postgres:16",
             "--list", f"/backup/{filename}"],
            capture_output=True, text=True,
        )
finally:
    secret.unlink(missing_ok=True)
archive = Path(target)
if (
    dump is None
    or listing is None
    or dump.returncode != 0
    or listing.returncode != 0
    or not listing.stdout.strip()
    or not archive.is_file()
    or archive.stat().st_size <= 0
):
    archive.unlink(missing_ok=True)
    print("OMNIPROD_ERROR=The database backup could not be created or verified.")
    sys.exit(60)
size = archive.stat().st_size
print(f"OMNIPROD_BACKUP_PATH={target}")
print(f"OMNIPROD_BACKUP_BYTES={size}")
PY
"""


def script_revisions(config: Config) -> str:
    return _header(config) + """
current=$(docker exec -w /app "$CONTAINER" alembic current)
heads=$(docker exec -w /app "$CONTAINER" alembic heads)
echo "OMNIPROD_CURRENT<<EOF"
printf '%s\n' "$current"
echo EOF
echo "OMNIPROD_HEADS<<EOF"
printf '%s\n' "$heads"
echo EOF
"""


def script_migrate(config: Config) -> str:
    return _header(config) + """
docker exec -w /app "$CONTAINER" alembic upgrade head
echo OMNIPROD_MIGRATED=1
"""


def script_nginx(config: Config) -> str:
    return _header(config) + """
if [[ "$(id -u)" -eq 0 ]]; then
  nginx -t
  systemctl reload nginx
  systemctl is-active nginx
else
  sudo -n nginx -t
  sudo -n systemctl reload nginx
  sudo -n systemctl is-active nginx
fi
echo OMNIPROD_NGINX_RELOAD=ok
"""


def script_public_health(config: Config) -> str:
    return _header(config) + """
curl -fsS "$API_URL/api/v1/health" >/dev/null
curl -fsS "$API_URL/api/v1/products" >/dev/null
curl -fsS "https://$DOMAIN/api/v1/health" >/dev/null
home=$(curl -fsS -o /dev/null -w '%{http_code}' "https://$DOMAIN/")
echo "OMNIPROD_HOME=$home"
if [[ "$home" != "200" ]]; then
  echo OMNIPROD_ERROR="The public homepage did not return HTTP 200."
  exit 70
fi
echo | openssl s_client -servername "$DOMAIN" -connect "$DOMAIN:443" 2>/dev/null | openssl x509 -noout -checkend 0 >/dev/null
state=$(docker inspect --format '{{.State.Status}}' "$CONTAINER")
nginx_state=$(systemctl is-active nginx || sudo -n systemctl is-active nginx)
echo "OMNIPROD_CONTAINER=$state"
echo "OMNIPROD_NGINX=$nginx_state"
if [[ "$state" != "running" || "$nginx_state" != "active" ]]; then
  echo OMNIPROD_ERROR="The container or Nginx is no longer active."
  exit 70
fi
echo OMNIPROD_PUBLIC=ok
"""


def script_rollback(config: Config, commit: str) -> str:
    if not COMMIT_RE.fullmatch(commit):
        raise DeploymentError("rollback", "The rollback commit is not a Git commit id.")
    return _header(config) + f"""
COMMIT={_quote(commit)}
dirty=$(server_changes)
if [[ -n "$dirty" ]]; then
  echo "OMNIPROD_ERROR<<EOF"
  echo "Rollback refused because the checkout has uncommitted changes."
  printf '%s\n' "$dirty"
  echo EOF
  exit 40
fi
git cat-file -e "$COMMIT^{{commit}}"
previous=$(git rev-parse --verify HEAD)
git reset --keep "$COMMIT"
docker compose -f "$COMPOSE" up -d --build
ready=0
for _ in $(seq 1 "$HEALTH_ATTEMPTS"); do
  if curl -fsS "$API_URL/api/v1/health" >/dev/null; then
    ready=1
    break
  fi
  sleep "$HEALTH_DELAY"
done
if [[ "$ready" != "1" ]]; then
  echo OMNIPROD_ERROR="The API did not become healthy after the code rollback."
  exit 51
fi
echo "OMNIPROD_PREVIOUS=$previous"
echo "OMNIPROD_NEW=$(git rev-parse --verify HEAD)"
echo OMNIPROD_ROLLBACK=ok
"""


def parse_fields(stdout: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    lines = stdout.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.startswith("OMNIPROD_") and "<<EOF" in line:
            key = line.removeprefix("OMNIPROD_").split("<<", 1)[0].strip().rstrip("=")
            index += 1
            block: list[str] = []
            while index < len(lines) and lines[index] != "EOF":
                block.append(lines[index])
                index += 1
            fields[key] = "\n".join(block)
        elif line.startswith("OMNIPROD_") and "=" in line:
            key, value = line.split("=", 1)
            fields[key.removeprefix("OMNIPROD_")] = value
        index += 1
    return fields


def revisions_in(text: str) -> list[str]:
    return REVISION_RE.findall(text or "")


class Deployer:
    def __init__(self, config: Config, transport, *, color: bool = False):
        self.config = config
        self.transport = transport
        self.report = Report(host=config.host, domain=config.domain, branch=config.branch)
        self.color = color
        self.trace: list[str] = []

    def remote(self, step: str, script: str, timeout: int | None = None) -> dict[str, str]:
        self.trace.append(step)
        result = self.transport.run(step, script, timeout or self.config.command_timeout)
        output = redact(result.stdout + "\n" + result.stderr)
        fields = parse_fields(result.stdout)
        if result.returncode != 0:
            message = fields.get("ERROR") or output or f"Remote step {step} failed."
            if "Permission denied (publickey)" in output:
                message = (
                    "The server only accepts an SSH key. "
                    "Use the passphrase for the key that works with a normal ssh login. "
                    + message
                )
            raise DeploymentError(step, redact(message))
        return fields

    def execute(self, *, dry_run: bool, skip_frontend: bool, skip_migrations: bool, rollback_code: str) -> int:
        self._local_preflight()
        self.remote("SSH connectivity", script_connect(), 30)
        self.report.mark("SSH connectivity", "SUCCESS")
        if rollback_code:
            return self._rollback(rollback_code)
        try:
            if not dry_run:
                self.remote("Deployment lock", script_lock(self.config), 30)
                self.report.mark("Deployment lock", "SUCCESS")
            self.remote("Pre-deployment checks", script_preflight(self.config), 120)
            self.report.mark("Pre-deployment checks", "SUCCESS")
            if dry_run:
                self._plan(skip_frontend, skip_migrations)
                return 0
            git = self.remote("Git deployment", script_git(self.config), 180)
            self.report.previous_commit = git.get("PREVIOUS", "")
            self.report.new_commit = git.get("NEW", "")
            self.report.mark("Git deployment", "SUCCESS")
            if skip_frontend:
                self.report.mark("Frontend", "SKIPPED", "File checks skipped. git pull still updated the static files.")
            else:
                self.remote("Frontend", script_frontend(self.config), 60)
                self.report.mark("Frontend", "SUCCESS")
            self.remote("Backend Docker build", script_backend(self.config), self.config.build_timeout)
            self.report.mark("Backend Docker build", "SUCCESS")
            self.report.mark("Backend startup", "SUCCESS")
            if skip_migrations:
                self._warn_if_schema_differs()
                self.report.mark("Database backup", "SKIPPED", "Skipped because migrations were skipped.")
                self.report.mark("Database migrations", "SKIPPED", "Alembic upgrade was not run.")
            else:
                self._backup_and_migrate()
            self.remote("Nginx configuration", script_nginx(self.config), 60)
            self.report.mark("Nginx configuration", "SUCCESS")
            self.report.mark("Nginx reload", "SUCCESS")
            self.remote("Production health checks", script_public_health(self.config), 90)
            self.report.mark("Local API health", "SUCCESS")
            self.report.mark("Public API health", "SUCCESS")
            self.report.mark("Website HTTPS", "SUCCESS")
            return 0 if not self.report.warned else 2
        finally:
            if not dry_run and "Deployment lock" in self.trace:
                try:
                    self.remote("Unlock", script_unlock(self.config), 30)
                except DeploymentError:
                    self.report.mark("Deployment lock release", "WARNING", f"Remove {LOCK_DIR} only after confirming no deployment is running.")

    def _local_preflight(self) -> None:
        if sys.version_info < (3, 11):
            raise DeploymentError("Local checks", "Python 3.11 or newer is required.")
        if shutil.which("ssh") is None:
            raise DeploymentError("Local checks", "The Windows OpenSSH client was not found on PATH.")
        self.report.mark("Local checks", "SUCCESS")

    def _plan(self, skip_frontend: bool, skip_migrations: bool) -> None:
        planned = [
            "Git fetch and fast-forward pull of production",
            "Frontend file check" if not skip_frontend else "Frontend file check skipped",
            "docker compose -f docker-compose.production.yml up -d --build",
            "Database backup and Alembic upgrade" if not skip_migrations else "Database backup and migrations skipped",
            "nginx -t and reload",
            "Local API, public API, homepage, and certificate checks",
        ]
        for item in planned:
            self.report.mark(item, "PLANNED")

    def _backup_and_migrate(self) -> None:
        fields = self.remote("Database revisions", script_revisions(self.config), 90)
        current, heads = self._require_single_head(fields)
        backup = self.remote("Database backup", script_backup(self.config), self.config.backup_timeout)
        self.report.backup_path = backup.get("BACKUP_PATH", "")
        self.report.backup_bytes = backup.get("BACKUP_BYTES", "")
        if not self.report.backup_path or not self.report.backup_bytes:
            raise DeploymentError("Database backup", "The backup did not report a verified archive.")
        self.report.mark("Database backup", "SUCCESS")
        if current == heads[0]:
            self.report.mark("Database migrations", "SUCCESS", f"Already at {current}.")
            return
        self.report.mark("Database revisions", "SUCCESS", f"{current} -> {heads[0]}")
        try:
            self.remote("Database migrations", script_migrate(self.config), self.config.command_timeout)
        except DeploymentError as exc:
            raise DeploymentError(
                "Database migrations",
                f"{exc.message} Backup retained at {self.report.backup_path}.",
            ) from exc
        confirmed = self.remote("Database revision check", script_revisions(self.config), 90)
        after, after_heads = self._require_single_head(confirmed)
        if after != after_heads[0]:
            raise DeploymentError(
                "Database migrations",
                f"Database is at {after}, expected {after_heads[0]}. Backup retained at {self.report.backup_path}.",
            )
        self.report.mark("Database migrations", "SUCCESS", after)

    def _warn_if_schema_differs(self) -> None:
        fields = self.remote("Database revisions", script_revisions(self.config), 90)
        current, heads = self._require_single_head(fields)
        if current != heads[0]:
            self.report.mark(
                "Schema check",
                "WARNING",
                f"Database revision {current} is behind {heads[0]}. The deployed code may expect the newer schema.",
            )

    def _require_single_head(self, fields: dict[str, str]) -> tuple[str, list[str]]:
        heads = revisions_in(fields.get("HEADS", ""))
        current_values = revisions_in(fields.get("CURRENT", ""))
        if len(heads) != 1:
            raise DeploymentError("Database migrations", "Alembic does not have exactly one head. No migration was applied.")
        if len(current_values) != 1:
            raise DeploymentError("Database migrations", "The current Alembic revision could not be read. No migration was applied.")
        return current_values[0], heads

    def _rollback(self, commit: str) -> int:
        self.remote("Deployment lock", script_lock(self.config), 30)
        try:
            result = self.remote("Code rollback", script_rollback(self.config, commit), self.config.build_timeout)
        finally:
            self.remote("Unlock", script_unlock(self.config), 30)
        self.report.previous_commit = result.get("PREVIOUS", "")
        self.report.new_commit = result.get("NEW", "")
        self.report.mark("Code rollback", "SUCCESS", "Database migrations were not changed.")
        self.report.mark("Database migrations", "SKIPPED", "A code rollback never downgrades the database.")
        return 0


def local_repository_warning() -> str:
    if not Path(".git").exists():
        return ""
    try:
        status = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True, check=False, timeout=20)
        branches = subprocess.run(
            ["git", "rev-parse", "production", "origin/production"],
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    notes: list[str] = []
    if status.stdout.strip():
        notes.append("This PC has uncommitted files. The Droplet deploys origin/production, not these local files.")
    ids = branches.stdout.split()
    if branches.returncode == 0 and len(ids) == 2 and ids[0] != ids[1]:
        notes.append("Local production and origin/production differ. Push the production branch before deploying.")
    return " ".join(notes)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Deploy the Omniprod production branch to the DigitalOcean Droplet over SSH."
    )
    parser.add_argument("--host", help=f"Droplet address. Defaults to {DEFAULT_HOST}.")
    parser.add_argument("--config", help="Local JSON configuration file. This file must stay out of Git.")
    parser.add_argument("--dry-run", action="store_true", help="Run read-only checks and print the planned changes.")
    parser.add_argument("--skip-frontend", action="store_true", help="Skip frontend file checks. Git pull still updates the files.")
    parser.add_argument("--skip-migrations", action="store_true", help="Do not back up or migrate the database.")
    parser.add_argument("--rollback-code", metavar="COMMIT", help="Move the clean production checkout back with git reset --keep and rebuild. Does not change the database.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    print("Starting Omniprod production deployment.", flush=True)
    color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    deployer: Deployer | None = None
    try:
        if args.rollback_code and not COMMIT_RE.fullmatch(args.rollback_code):
            raise DeploymentError("rollback", "Pass a 7 to 40 character Git commit id.")
        config_path = Path(args.config) if args.config else default_config_path()
        config = load_config(config_path, args.host)
        transport = SshTransport(config)
        try:
            deployer = Deployer(config, transport, color=color)
            code = deployer.execute(
                dry_run=args.dry_run,
                skip_frontend=args.skip_frontend,
                skip_migrations=args.skip_migrations,
                rollback_code=args.rollback_code or "",
            )
        finally:
            transport.close()
    except DeploymentError as exc:
        report = deployer.report if deployer is not None else Report(host=args.host or DEFAULT_HOST, domain=DOMAIN)
        report.mark(exc.stage, "FAILED", redact(exc.message))
        print(report.render(color=color), flush=True)
        print(redact(str(exc)), file=sys.stderr, flush=True)
        return 1
    except Exception as exc:
        print(f"Deployment stopped before it could finish: {exc}", file=sys.stderr, flush=True)
        return 1
    warning = local_repository_warning()
    if warning:
        print(warning)
        print()
    print(deployer.report.render(color=color), flush=True)
    return code
