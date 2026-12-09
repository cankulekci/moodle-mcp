"""Configuration and secret lookup.

The token is never stored in code or printed. Lookup order:
  1. env var MOODLE_TOKEN
  2. MOODLE_TOKEN in the project's .env file (gitignored)
  3. macOS Keychain, generic password: service "moodle-mcp", account = Moodle host
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

PROJECT_DIR = Path(__file__).resolve().parents[2]
DEFAULT_URL = "https://moodle.rwth-aachen.de"
KEYCHAIN_SERVICE = "moodle-mcp"


def _read_dotenv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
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


def user_env_path() -> Path:
    """Token file that survives `uv tool upgrade`. Not inside the tool install."""
    base = Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser() / "moodle-mcp"
    return base / ".env"


_DOTENV = _read_dotenv(PROJECT_DIR / ".env")
_USER_DOTENV = _read_dotenv(user_env_path())


def setting(name: str, default: str | None = None) -> str | None:
    return os.environ.get(name) or _DOTENV.get(name) or _USER_DOTENV.get(name) or default


def moodle_url() -> str:
    return (setting("MOODLE_URL", DEFAULT_URL) or DEFAULT_URL).rstrip("/")


def moodle_host(url: str | None = None) -> str:
    return urlparse(url or moodle_url()).netloc


def ders_dir() -> Path:
    return Path(setting("MOODLE_DERS_DIR", "~/Downloads/Ders")).expanduser()


def state_dir() -> Path:
    if setting("MOODLE_STATE_DIR"):
        base = Path(setting("MOODLE_STATE_DIR")).expanduser()
    elif sys.platform == "darwin":
        base = Path("~/Library/Application Support/moodle-mcp").expanduser()
    else:
        base = Path(os.environ.get("XDG_STATE_HOME", "~/.local/state")).expanduser() / "moodle-mcp"
    base.mkdir(parents=True, exist_ok=True)
    return base


def cache_dir() -> Path:
    if sys.platform == "darwin":
        base = Path("~/Library/Caches/moodle-mcp").expanduser()
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME", "~/.cache")).expanduser() / "moodle-mcp"
    base.mkdir(parents=True, exist_ok=True)
    return base


# --- Keychain -----------------------------------------------------------------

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


def keychain_set(account: str, secret: str) -> None:
    """Store secret in the login keychain without putting it on a command line.

    `security -i` reads commands from stdin, so the secret travels through a pipe
    instead of argv (argv is visible to other processes via `ps`).
    """
    if sys.platform != "darwin":
        raise RuntimeError("Keychain storage is only available on macOS; use --store dotenv")
    if not secret.isalnum() or not account.replace(".", "").replace("-", "").replace(":", "").isalnum():
        raise ValueError("unexpected characters in token or account")
    cmd = (
        f'add-generic-password -U -s "{KEYCHAIN_SERVICE}" -a "{account}" '
        f'-l "moodle-mcp ({account})" -j "Moodle web service token used by moodle-mcp" -w "{secret}"\n'
    )
    res = subprocess.run(["/usr/bin/security", "-i"], input=cmd, capture_output=True, text=True, timeout=30)
    if res.returncode != 0 or "error" in res.stderr.lower():
        raise RuntimeError(f"security add-generic-password failed: {res.stderr.strip()}")


def keychain_delete(account: str) -> bool:
    res = subprocess.run(
        ["/usr/bin/security", "delete-generic-password", "-s", KEYCHAIN_SERVICE, "-a", account],
        capture_output=True, text=True, timeout=30,
    )
    return res.returncode == 0


def find_token() -> tuple[str | None, str]:
    """Return (token, source-description). Never logs the token."""
    if os.environ.get("MOODLE_TOKEN"):
        return os.environ["MOODLE_TOKEN"].strip(), "env MOODLE_TOKEN"
    if _DOTENV.get("MOODLE_TOKEN"):
        return _DOTENV["MOODLE_TOKEN"].strip(), f"{PROJECT_DIR / '.env'}"
    if _USER_DOTENV.get("MOODLE_TOKEN"):
        return _USER_DOTENV["MOODLE_TOKEN"].strip(), str(user_env_path())
    tok = keychain_get(moodle_host())
    if tok:
        return tok, f"macOS Keychain (service={KEYCHAIN_SERVICE}, account={moodle_host()})"
    return None, "not found"
