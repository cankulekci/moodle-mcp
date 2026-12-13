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
import shutil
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


HANDLER_VERSION = "2"  # bump when the AppleScript below changes, so old handlers are rebuilt


def _handler_app() -> Path:
    return state_dir() / "sso-handler.app"


def _inbox() -> Path:
    return state_dir() / "sso-launch.url"


def _waiting_marker() -> Path:
    """Exists only while capture_launch waits: a stray moodlemcp:// link at another time is ignored."""
    return state_dir() / "sso-waiting"


def _applescript(inbox: str, marker: str) -> str:
    """The handler writes the link with AppleScript file I/O. Only file paths ever reach a shell
    command line, never the link with the token (a command line is visible to other processes)."""
    q = lambda p: p.replace("\\", "\\\\").replace('"', '\\"')  # noqa: E731
    return f"""on open location theURL
    set inboxPath to "{q(inbox)}"
    set markerPath to "{q(marker)}"
    try
        do shell script "test -f " & quoted form of markerPath
    on error
        return
    end try
    set tmpPath to do shell script "umask 077; mktemp " & quoted form of (inboxPath & ".XXXXXX")
    set fh to open for access (POSIX file tmpPath) with write permission
    try
        set eof fh to 0
        write theURL to fh as «class utf8»
        close access fh
    on error
        try
            close access fh
        end try
        do shell script "rm -f " & quoted form of tmpPath
        return
    end try
    do shell script "mv -f " & quoted form of tmpPath & " " & quoted form of inboxPath
end open location
"""


def _ensure_handler() -> Path:
    """Register moodlemcp:// with a background AppleScript applet. macOS only."""
    if not os.path.isfile(_LSREGISTER):
        raise RuntimeError("URL-scheme registration is only implemented on macOS")
    app = _handler_app()
    plist_path = app / "Contents" / "Info.plist"
    current = False
    if plist_path.is_file():
        try:
            with open(plist_path, "rb") as fh:
                current = plistlib.load(fh).get("MoodleMCPHandlerVersion") == HANDLER_VERSION
        except (OSError, plistlib.InvalidFileException):
            current = False
    if not current:
        if app.exists():
            shutil.rmtree(app)  # our own generated applet from an older version
        subprocess.run(
            ["osacompile", "-o", str(app)],
            input=_applescript(str(_inbox()), str(_waiting_marker())),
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
        info["MoodleMCPHandlerVersion"] = HANDLER_VERSION
        info["CFBundleURLTypes"] = [{
            "CFBundleURLName": "moodle-mcp token callback",
            "CFBundleURLSchemes": [SCHEME],
        }]
        with open(plist_path, "wb") as fh:
            plistlib.dump(info, fh)
    subprocess.run([_LSREGISTER, "-f", str(app)], check=False, capture_output=True)
    return app


def _unregister(app: Path) -> None:
    subprocess.run([_LSREGISTER, "-u", str(app)], check=False, capture_output=True)


def capture_launch(launch: str, timeout: float = 180) -> str:
    """Open launch in the default browser and return the moodlemcp:// link."""
    if "urlscheme=moodlemcp" not in launch:
        raise RuntimeError("launch URL must use urlscheme=moodlemcp so the default browser can call us back")
    app = _ensure_handler()
    inbox, marker = _inbox(), _waiting_marker()
    inbox.unlink(missing_ok=True)
    marker.touch(mode=0o600)
    try:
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
                found = extract_launch_url(raw)
                if found:
                    return found
                raise RuntimeError("the browser returned a link this tool does not understand")
            time.sleep(0.25)
        raise RuntimeError(
            f"no token after {int(timeout)}s. Allow the “open moodle-mcp” prompt, or click the launch link. "
            "If the official Moodle app opened instead, the site forced its scheme — use --method paste."
        )
    finally:
        marker.unlink(missing_ok=True)
        inbox.unlink(missing_ok=True)
        _unregister(app)
