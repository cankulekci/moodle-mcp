"""Configuration and secret lookup.

The token is never stored in code or printed. Lookup order, first match for the
Moodle site in use wins:
  1. env var MOODLE_TOKEN
  2. MOODLE_TOKEN in the project's .env file (source checkouts only; gitignored)
  3. MOODLE_TOKEN in ~/.config/moodle-mcp/.env (`moodle-mcp-token --store dotenv`)
  4. macOS Keychain, generic password: service "moodle-mcp", account = Moodle host

A token belongs to one site. A token from the environment or a .env file is used
only for that source's MOODLE_URL, or for the configured URL when it names none.
The .env files are re-read when they change, so a new token works without a restart.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit

PROJECT_DIR = Path(__file__).resolve().parents[2]
DEFAULT_URL = "https://moodle.rwth-aachen.de"
KEYCHAIN_SERVICE = "moodle-mcp"
DEFAULT_COURSES_DIR = "~/Moodle"
LEGACY_COURSES_DIR = "~/Downloads/Ders"  # the default before 0.2; kept when it already exists
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
_URL_SUFFIXES = ("/webservice/rest/server.php", "/login/index.php", "/my/index.php", "/my", "/index.php")


class ConfigError(ValueError):
    """A setting is missing or unsafe. The message says what to change."""


# --- .env files -------------------------------------------------------------------

def _parse_dotenv(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"":
            val = val[1:-1]
        values[key] = val
    return values


_dotenv_cache: dict[Path, tuple[tuple[int, int], dict[str, str]]] = {}
_dotenv_lock = threading.Lock()


def _read_dotenv(path: Path | None) -> dict[str, str]:
    """Parsed .env, re-read only when the file changed (mtime or size)."""
    if path is None:
        return {}
    try:
        st = path.stat()
    except OSError:
        return {}
    stamp = (st.st_mtime_ns, st.st_size)
    with _dotenv_lock:
        hit = _dotenv_cache.get(path)
        if hit and hit[0] == stamp:
            return hit[1]
    try:
        values = _parse_dotenv(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        values = {}
    with _dotenv_lock:
        _dotenv_cache[path] = (stamp, values)
    return values


def project_env_path() -> Path | None:
    """The checkout's .env. None for an installed wheel, whose parent folders are not a project."""
    if (PROJECT_DIR / "pyproject.toml").is_file():
        return PROJECT_DIR / ".env"
    return None


def user_env_path() -> Path:
    """Token file that survives `uv tool upgrade`. Not inside the tool install."""
    base = Path(os.environ.get("XDG_CONFIG_HOME") or "~/.config").expanduser() / "moodle-mcp"
    return base / ".env"


def setting(name: str, default: str | None = None) -> str | None:
    return (os.environ.get(name) or _read_dotenv(project_env_path()).get(name)
            or _read_dotenv(user_env_path()).get(name) or default)


def setting_flag(name: str) -> bool:
    return (setting(name) or "").strip().lower() in ("1", "true", "yes", "on")


def write_private_text(path: Path, text: str) -> None:
    """Replace a small config file atomically, readable by the user only (0600)."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _dotenv_key(line: str) -> str:
    return line.strip().partition("=")[0].strip().removeprefix("export ").strip()


# --- Site -------------------------------------------------------------------------

def normalize_url(url: str | None) -> str:
    """'moodle.example.org/my/' -> 'https://moodle.example.org'. Keeps a sub-path like /moodle."""
    url = (url or "").strip()
    if not url:
        return DEFAULT_URL
    if "://" not in url:
        url = "https://" + url
    parts = urlsplit(url)
    path = parts.path.rstrip("/")
    for suffix in _URL_SUFFIXES:
        if path.endswith(suffix):
            path = path[: -len(suffix)]
            break
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}{path.rstrip('/')}"


def moodle_url() -> str:
    return normalize_url(setting("MOODLE_URL", DEFAULT_URL))


def check_url(url: str) -> str:
    """The URL if a token may be sent to it; ConfigError otherwise."""
    parts = urlsplit(url)
    if parts.scheme not in ("https", "http") or not parts.hostname:
        raise ConfigError(f"MOODLE_URL must look like https://moodle.example.org (got {url!r}).")
    if parts.username or parts.password:
        raise ConfigError("MOODLE_URL must not contain a user name or password.")
    if parts.scheme == "http" and parts.hostname not in _LOCAL_HOSTS and not setting_flag("MOODLE_ALLOW_HTTP"):
        raise ConfigError(
            f"MOODLE_URL {url} uses plain http, which would send the token unencrypted. "
            "Use https://, or set MOODLE_ALLOW_HTTP=1 for a local test server."
        )
    return url


def moodle_host(url: str | None = None) -> str:
    return urlsplit(url or moodle_url()).netloc.lower()


def same_site(a: str | None, b: str | None) -> bool:
    """Same Moodle, ignoring http/https and trailing slashes."""
    return normalize_url(a).split("://", 1)[1] == normalize_url(b).split("://", 1)[1]


# --- Folders ----------------------------------------------------------------------

def courses_dir() -> Path:
    """Root for downloaded course files: MOODLE_COURSES_DIR (or the older MOODLE_DERS_DIR)."""
    value = setting("MOODLE_COURSES_DIR") or setting("MOODLE_DERS_DIR")
    if value:
        return Path(value).expanduser()
    legacy = Path(LEGACY_COURSES_DIR).expanduser()
    return legacy if legacy.is_dir() else Path(DEFAULT_COURSES_DIR).expanduser()


ders_dir = courses_dir  # name used before 0.2


def _private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def state_dir() -> Path:
    if setting("MOODLE_STATE_DIR"):
        base = Path(setting("MOODLE_STATE_DIR")).expanduser()
    elif sys.platform == "darwin":
        base = Path("~/Library/Application Support/moodle-mcp").expanduser()
    else:
        base = Path(os.environ.get("XDG_STATE_HOME") or "~/.local/state").expanduser() / "moodle-mcp"
    return _private_dir(base)


def cache_dir() -> Path:
    if setting("MOODLE_CACHE_DIR"):
        base = Path(setting("MOODLE_CACHE_DIR")).expanduser()
    elif sys.platform == "darwin":
        base = Path("~/Library/Caches/moodle-mcp").expanduser()
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or "~/.cache").expanduser() / "moodle-mcp"
    return _private_dir(base)


def extra_dirs() -> list[Path]:
    """MOODLE_EXTRA_DIRS: more folders (os.pathsep-separated) that tools may read and write."""
    raw = setting("MOODLE_EXTRA_DIRS") or ""
    return [Path(p.strip()).expanduser() for p in raw.split(os.pathsep) if p.strip()]


def allowed_roots() -> list[Path]:
    return [courses_dir(), cache_dir(), *extra_dirs()]


# --- Keychain -----------------------------------------------------------------------

def keychain_get(account: str) -> str | None:
    if sys.platform != "darwin":
        return None
    try:
        res = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", account, "-w"],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    return res.stdout.strip() or None


def _check_account(account: str) -> None:
    if not account or not account.replace(".", "").replace("-", "").replace(":", "").isalnum():
        raise ValueError("unexpected characters in the Moodle host name")


def keychain_set(account: str, secret: str) -> None:
    """Store secret in the login keychain without putting it on a command line.

    `security -i` reads commands from stdin, so the secret travels through a pipe
    instead of argv (argv is visible to other processes via `ps`).
    """
    if sys.platform != "darwin":
        raise RuntimeError("Keychain storage is only available on macOS; use --store dotenv")
    _check_account(account)
    if not secret.isalnum():
        raise ValueError("unexpected characters in the token")
    cmd = (
        f'add-generic-password -U -s "{KEYCHAIN_SERVICE}" -a "{account}" '
        f'-l "moodle-mcp ({account})" -j "Moodle web service token used by moodle-mcp" -w "{secret}"\n'
    )
    res = subprocess.run(["/usr/bin/security", "-i"], input=cmd, capture_output=True, text=True, timeout=30)
    if res.returncode != 0 or "error" in res.stderr.lower():
        raise RuntimeError(f"security add-generic-password failed: {res.stderr.strip()}")


def keychain_delete(account: str) -> bool:
    if sys.platform != "darwin":
        return False
    try:
        res = subprocess.run(
            ["/usr/bin/security", "delete-generic-password", "-s", KEYCHAIN_SERVICE, "-a", account],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return res.returncode == 0


# --- Token ------------------------------------------------------------------------

def _dotenv_sources() -> list[tuple[Path, dict[str, str]]]:
    return [(p, _read_dotenv(p)) for p in (project_env_path(), user_env_path()) if p is not None]


def find_token(url: str | None = None) -> tuple[str | None, str]:
    """Return (token, source description) for `url` (default: the configured site). Never logs the token."""
    want = normalize_url(url) if url else moodle_url()
    configured = moodle_url()
    env_tok = (os.environ.get("MOODLE_TOKEN") or "").strip()
    if env_tok and same_site(os.environ.get("MOODLE_URL") or configured, want):
        return env_tok, "env MOODLE_TOKEN"
    for path, values in _dotenv_sources():
        tok = (values.get("MOODLE_TOKEN") or "").strip()
        if tok and same_site(values.get("MOODLE_URL") or configured, want):
            return tok, str(path)
    host = moodle_host(want)
    tok = keychain_get(host)
    if tok:
        return tok, f"macOS Keychain (service={KEYCHAIN_SERVICE}, account={host})"
    return None, "not found"


def save_dotenv_token(url: str, token: str) -> Path:
    """Write MOODLE_URL and MOODLE_TOKEN to the user .env (0600), keeping its other lines."""
    path = user_env_path()
    lines: list[str] = []
    if path.is_file():
        lines = [ln for ln in path.read_text(encoding="utf-8").splitlines()
                 if _dotenv_key(ln) not in ("MOODLE_TOKEN", "MOODLE_URL")]
    lines += [f"MOODLE_URL={normalize_url(url)}", f"MOODLE_TOKEN={token}"]
    write_private_text(path, "\n".join(lines) + "\n")
    return path


def forget_dotenv_token(url: str) -> list[Path]:
    """Remove MOODLE_TOKEN for `url` from the .env files. Returns the files changed."""
    changed: list[Path] = []
    configured = moodle_url()
    for path, values in _dotenv_sources():
        if not values.get("MOODLE_TOKEN") or not same_site(values.get("MOODLE_URL") or configured, url):
            continue
        keep = [ln for ln in path.read_text(encoding="utf-8").splitlines() if _dotenv_key(ln) != "MOODLE_TOKEN"]
        write_private_text(path, "\n".join(keep) + ("\n" if keep else ""))
        changed.append(path)
    return changed
