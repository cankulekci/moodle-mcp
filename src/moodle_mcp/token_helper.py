"""Get a Moodle web service token and store it (Keychain or .env).

Run this yourself in your own terminal:

    moodle-mcp-token          (from a git checkout: uv run moodle-mcp-token)

Methods
  sso       (default for SSO sites like RWTHmoodle) — opens your default
            browser. You log in there. The token comes back through a local
            moodlemcp:// handler (macOS). Safari, Chrome, Firefox, Arc and Edge
            all use it. Other systems, and a failed capture, paste the link.
            Your password never touches this tool. --no-browser only prints the link.
  paste     — paste a token you copied from Moodle → Profil → Sicherheitsschlüssel.
  password  — classic /login/token.php with username + password (only works on
            sites with manual Moodle accounts; NOT on RWTHmoodle, which uses SSO).

Nothing secret is ever printed. Pasted input is read with getpass (no echo).
Run it in a real terminal: an agent or a script cannot answer the prompts, and must
never ask the user for a password or token.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import getpass
import hashlib
import os
import re
import secrets
import sys
import webbrowser
from urllib.parse import unquote

import httpx

from . import config
from .client import USER_AGENT, MoodleClient, MoodleError

SERVICE = "moodle_mobile_app"


def public_config(url: str) -> dict:
    r = httpx.post(
        f"{url}/lib/ajax/service-nologin.php",
        params={"info": "tool_mobile_get_public_config"},
        json=[{"index": 0, "methodname": "tool_mobile_get_public_config", "args": {}}],
        headers={"User-Agent": USER_AGENT}, timeout=30,
    )
    r.raise_for_status()
    data = r.json()[0]
    if data.get("error"):
        raise RuntimeError(f"tool_mobile_get_public_config failed: {data}")
    return data["data"]


def decode_launch_result(pasted: str, url: str, passport: str) -> str:
    """moodlemobile://token=BASE64(md5(wwwroot+passport):::TOKEN[:::PRIVATETOKEN]) -> TOKEN"""
    s = unquote(pasted.strip().strip("'\""))
    m = re.search(r"token=([A-Za-z0-9+/=_-]+)", s)
    if not m:
        if not s:
            hint = "nothing was pasted (empty clipboard?)"
        elif s.lower().startswith(("http://", "https://")):
            hint = f"pasted a web address ({len(s)} characters), not the app link"
        else:
            # nothing of the pasted text is echoed: it may hold a secret in another form
            hint = f"pasted {len(s)} characters, which is not the app link"
        raise ValueError(f"No 'token=' found: {hint}. Paste the whole link starting with moodlemobile://token=")
    b64 = m.group(1)
    b64 += "=" * (-len(b64) % 4)
    try:
        raw = base64.b64decode(b64.replace("-", "+").replace("_", "/")).decode()
    except (binascii.Error, UnicodeDecodeError) as e:
        raise ValueError(f"Could not decode the link: {e}") from None
    parts = raw.split(":::")
    if len(parts) < 2:
        raise ValueError("Unexpected token format.")
    signature, token = parts[0], parts[1]
    expected = hashlib.md5((url + passport).encode()).hexdigest()
    if signature != expected:
        raise ValueError(
            "Signature mismatch: this link was not produced for the launch URL shown above "
            "(or for a different Moodle). Open the link printed by this run and try again."
        )
    if not re.fullmatch(r"[A-Za-z0-9]{16,64}", token):
        raise ValueError("Decoded token has an unexpected format.")
    return token


def _need_terminal(what: str) -> None:
    if not sys.stdin.isatty():
        sys.exit(f"{what} needs a real terminal (no keyboard input here). Run `moodle-mcp-token` yourself in "
                 "Terminal; an assistant must never ask for your password or token.")


def method_sso(url: str, no_browser: bool, timeout: float = 180) -> str:
    from .sso_browser import launch_url
    passport = secrets.token_hex(8)
    launch = launch_url(url, passport, SERVICE)
    if not no_browser:
        from .sso_browser import capture_launch
        try:
            return decode_launch_result(capture_launch(launch, timeout=timeout), url, passport)
        except Exception as e:  # noqa: BLE001
            print(f"  Browser capture did not finish ({e}).\n  Paste the link instead.\n")
    _need_terminal("Pasting the link")
    print(
        "\n1) Make sure you are logged in to Moodle in your browser (RWTH Single Sign On).\n"
        "2) Open this link in the same browser (opening it now if possible):\n\n"
        f"   {launch}\n\n"
        "3) The page shows a link like 'Tippen Sie hier, falls sich die mobile App nicht öffnet'\n"
        "   (EN: 'Click here to launch the app'). Right-click it and choose 'Copy Link Address'\n"
        "   (Chrome: 'Link-Adresse kopieren', Safari: 'Link kopieren', Firefox: 'Copy Link'),\n"
        "   not the link text. The address starts with moodlemcp://token= or moodlemobile://token=.\n"
        "   If the browser tried to open an app and failed, copy that URL from the address bar or the\n"
        "   developer console ('Failed to launch …'), not from this chat.\n"
        "4) Paste the link below (input is hidden).\n"
    )
    if not no_browser:
        try:
            webbrowser.open(launch)
        except webbrowser.Error:
            print("  (could not open a browser; open the link above yourself)")
    for _ in range(3):
        pasted = getpass.getpass("moodlemobile://token=… link: ")
        try:
            return decode_launch_result(pasted, url, passport)
        except ValueError as e:
            print(f"  ✗ {e}")
    sys.exit("Giving up after 3 attempts.")


def method_paste() -> str:
    _need_terminal("Pasting a token")
    print("\nMoodle -> Profil -> Einstellungen -> Sicherheitsschlüssel (Security keys):\n"
          "copy the key for 'Moodle mobile web service' and paste it below (input is hidden).\n")
    tok = getpass.getpass("Token: ").strip()
    if not re.fullmatch(r"[A-Za-z0-9]{16,64}", tok):
        sys.exit("That does not look like a Moodle token.")
    return tok


def method_password(url: str) -> str:
    _need_terminal("Password login")
    print("\nUsername/password login via /login/token.php. Credentials go only to "
          f"{url} and are not stored.\n")
    username = input("Moodle username: ").strip()
    password = getpass.getpass("Moodle password (hidden): ")
    r = httpx.post(f"{url}/login/token.php", data={"username": username, "password": password, "service": SERVICE},
                   headers={"User-Agent": USER_AGENT}, timeout=30)
    del password
    js = r.json()
    if "token" not in js:
        sys.exit(f"Login failed: {js.get('error') or js.get('errorcode') or 'unknown error'}")
    return js["token"]


def store(token: str, where: str, url: str) -> str:
    if where == "keychain":
        config.keychain_set(config.moodle_host(url), token)
        return f"macOS Keychain (service '{config.KEYCHAIN_SERVICE}', account '{config.moodle_host(url)}')"
    return str(config.save_dotenv_token(url, token))


def main() -> None:
    ap = argparse.ArgumentParser(description="Get and store a Moodle web service token for moodle-mcp.")
    ap.add_argument("--url", default=config.moodle_url(), help="Moodle base URL (default: %(default)s)")
    ap.add_argument("--method", choices=["auto", "sso", "paste", "password"], default="auto")
    ap.add_argument("--store", choices=["keychain", "dotenv"], default="keychain" if sys.platform == "darwin" else "dotenv")
    ap.add_argument("--no-browser", action="store_true", help="only print the launch link")
    ap.add_argument("--timeout", type=float, default=180, help="seconds to wait for the browser (default: 180)")
    ap.add_argument("--check", action="store_true", help="only test the token stored for --url")
    ap.add_argument("--forget", action="store_true", help="remove the token for --url (Keychain and .env files)")
    args = ap.parse_args()
    url = config.normalize_url(args.url)
    try:
        config.check_url(url)
    except config.ConfigError as e:
        sys.exit(str(e))

    if args.forget:
        removed = []
        if config.keychain_delete(config.moodle_host(url)):
            removed.append("macOS Keychain")
        removed += [str(p) for p in config.forget_dotenv_token(url)]
        print(f"Removed the token for {url} from: {', '.join(removed)}." if removed else f"No stored token for {url}.")
        if os.environ.get("MOODLE_TOKEN"):
            print("Note: MOODLE_TOKEN is still set in this shell's environment.")
        return

    if args.check:
        tok, src = config.find_token(url)
        if not tok:
            sys.exit(f"No token stored for {url}.")
        try:
            info = MoodleClient(url, tok).site_info()
        except MoodleError as e:
            sys.exit(f"The token from {src} does not work: {e}")
        print(f"OK — token from {src} works: {info.get('fullname')} on {info.get('sitename')} "
              f"({len(info.get('functions', []))} functions).")
        return

    try:
        pc = public_config(url)
        print(f"Site: {pc.get('sitename')} — web services: {'on' if pc.get('enablewebservices') else 'OFF'}, "
              f"mobile service: {'on' if pc.get('enablemobilewebservice') else 'OFF'}, "
              f"login type: {({1: 'in-app', 2: 'browser/SSO', 3: 'embedded browser'}).get(pc.get('typeoflogin'), '?')}")
        if not pc.get("enablemobilewebservice"):
            sys.exit("This site has the mobile web service disabled, so no user token can be obtained.")
    except Exception as e:  # noqa: BLE001
        print(f"(could not read public config: {e})")
        pc = {}

    method = args.method
    if method == "auto":
        # without the public config the login type is unknown: SSO works on every site, password login does not
        method = "password" if pc.get("typeoflogin") == 1 and not pc.get("identityproviders") else "sso"
    if method == "password" and pc.get("typeoflogin") in (2, 3):
        print("Note: this site logs in via SSO; password login will most likely fail. Use --method sso.")

    token = {"sso": lambda: method_sso(url, args.no_browser, args.timeout), "paste": method_paste,
             "password": lambda: method_password(url)}[method]()

    try:
        info = MoodleClient(url, token).site_info()
    except MoodleError as e:
        sys.exit(f"Token check failed: {e}")
    where = store(token, args.store, url)
    print(f"\n✓ Logged in as {info.get('fullname')} ({info.get('username')}) on {info.get('sitename')}.")
    print(f"✓ {len(info.get('functions', []))} web service functions available; file downloads "
          f"{'allowed' if info.get('downloadfiles') else 'NOT allowed'}.")
    print(f"✓ Token stored in {where}. It was not printed.")
    print("The moodle MCP server picks it up on its next tool call; no restart needed.")


if __name__ == "__main__":
    main()
