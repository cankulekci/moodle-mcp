"""Open the Moodle launch URL in the default browser and catch the token.

Moodle sends the token to a custom URL scheme, not to localhost. A small local
handler is registered for `moodlemcp://`. Safari, Chrome, Firefox, Arc, Edge
and the rest all hand that scheme to the OS, so the browser the user already
uses for RWTH SSO is the one that opens. The token is written to a 0600 file
and never printed.
"""

from __future__ import annotations

import os
import plistlib
import re
import subprocess
import time
import urllib.parse
import webbrowser
from pathlib import Path

from .config import state_dir

SCHEME = "moodlemcp"
LAUNCH_RE = re.compile(r"(?:moodlemobile|moodlemcp)://token=[A-Za-z0-9+/=_%-]+")
_LSREGISTER = (
    "/System/Library/Frameworks/CoreServices.framework/Frameworks/"
    "LaunchServices.framework/Support/lsregister"
)


def extract_launch_url(blob: str) -> str | None:
    if not blob:
        return None
    m = LAUNCH_RE.search(blob.replace("\\/", "/"))
    return urllib.parse.unquote(m.group(0)) if m else None


def launch_url(base_url: str, passport: str, service: str = "moodle_mobile_app") -> str:
    return (
        f"{base_url.rstrip('/')}/admin/tool/mobile/launch.php"
        f"?service={service}&passport={passport}&urlscheme={SCHEME}&confirmed=1"
    )


def _handler_app() -> Path:
    return state_dir() / "sso-handler.app"


def _inbox() -> Path:
    return state_dir() / "sso-launch.url"


def _ensure_handler() -> Path:
    """Register moodlemcp:// with a background AppleScript applet. macOS only."""
    if not os.path.isfile(_LSREGISTER):
        raise RuntimeError("URL-scheme registration is only implemented on macOS")
    app = _handler_app()
    plist_path = app / "Contents" / "Info.plist"
    if not plist_path.is_file() or SCHEME not in plist_path.read_text(encoding="utf-8", errors="replace"):
        inbox = str(_inbox()).replace("\\", "\\\\").replace('"', '\\"')
        script = (
            "on open location theURL\n"
            f'    do shell script "umask 077; printf %s " & quoted form of theURL & " > " & quoted form of "{inbox}"\n'
            "end open location\n"
        )
        subprocess.run(
            ["osacompile", "-o", str(app)],
            input=script,
            text=True,
            check=True,
            capture_output=True,
        )
        with open(plist_path, "rb") as fh:
            info = plistlib.load(fh)
        info["CFBundleIdentifier"] = "local.moodle-mcp.sso"
        info["CFBundleName"] = "moodle-mcp"
        info["LSUIElement"] = True
        info["LSBackgroundOnly"] = True
        info["CFBundleURLTypes"] = [{
            "CFBundleURLName": "moodle-mcp token callback",
            "CFBundleURLSchemes": [SCHEME],
        }]
        with open(plist_path, "wb") as fh:
            plistlib.dump(info, fh)
    subprocess.run([_LSREGISTER, "-f", str(app)], check=False, capture_output=True)
    return app


def capture_launch(launch: str, timeout: float = 180) -> str:
    """Open launch in the default browser and return the moodlemcp:// link."""
    if "urlscheme=moodlemcp" not in launch:
        raise RuntimeError("launch URL must use urlscheme=moodlemcp so the default browser can call us back")
    _ensure_handler()
    inbox = _inbox()
    if inbox.exists():
        inbox.unlink()
    print(
        "\nOpening your default browser. Log in there if asked — that is the browser you already use for RWTH.\n"
        "If it asks to open “moodle-mcp”, allow it. That is the token coming back; the password stays in the browser.\n"
        "If you only see “click here to launch the app”, click that link.\n"
    )
    if not webbrowser.open(launch):
        raise RuntimeError(f"could not open the default browser. Open this yourself:\n{launch}")
    deadline = time.time() + timeout
    while time.time() < deadline:
        if inbox.exists() and inbox.stat().st_size > 0:
            raw = inbox.read_text(encoding="utf-8", errors="replace")
            inbox.unlink()
            found = extract_launch_url(raw)
            if found:
                return found
            raise RuntimeError("the browser returned a link this tool does not understand")
        time.sleep(0.25)
    raise RuntimeError(
        f"no token after {int(timeout)}s. Allow the “open moodle-mcp” prompt, or click the launch link. "
        "If the official Moodle app opened instead, the site forced its scheme — use --method paste."
    )
