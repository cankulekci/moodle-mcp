"""Thin Moodle Web Services REST client.

Only POST is used so the token travels in the request body, never in a URL
(URLs end up in logs and exception messages).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

def _package_version() -> str:
    from importlib.metadata import PackageNotFoundError, version
    for dist in ("rwth-moodle-mcp", "moodle-mcp"):
        try:
            return version(dist)
        except PackageNotFoundError:
            continue
    return "0.1.3"


VERSION = _package_version()
USER_AGENT = f"moodle-mcp/{VERSION} (+local MCP server)"


class MoodleError(RuntimeError):
    def __init__(self, message: str, errorcode: str | None = None):
        super().__init__(message)
        self.errorcode = errorcode


def flatten_params(obj: Any, prefix: str = "") -> dict[str, str]:
    """Encode nested params the way Moodle's REST server expects:
    {"courseids": [1, 2]} -> {"courseids[0]": "1", "courseids[1]": "2"}."""
    out: dict[str, str] = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.update(flatten_params(v, f"{prefix}[{k}]" if prefix else str(k)))
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            out.update(flatten_params(v, f"{prefix}[{i}]"))
    elif isinstance(obj, bool):
        out[prefix] = "1" if obj else "0"
    elif obj is None:
        pass
    else:
        out[prefix] = str(obj)
    return out


def strip_query(url: str) -> str:
    p = urlsplit(url)
    return urlunsplit((p.scheme, p.netloc, p.path, "", ""))


class MoodleClient:
    def __init__(self, base_url: str, token: str, timeout: float = 60.0):
        self.base_url = base_url.rstrip("/")
        self._token = token
        self._http = httpx.Client(
            timeout=httpx.Timeout(timeout, connect=20.0),
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT},
        )
        self._site_info: dict | None = None

    # -- helpers ---------------------------------------------------------------
    def _clean(self, text: str) -> str:
        return text.replace(self._token, "***") if self._token else text

    def call(self, wsfunction: str, **params: Any) -> Any:
        data = {
            "wstoken": self._token, "wsfunction": wsfunction, "moodlewsrestformat": "json",
            # apply Moodle filters server-side: resolves multilang names (DE/EN) to the user's language
            "moodlewssettingfilter": "true", "moodlewssettingfileurl": "true",
        }
        data.update(flatten_params(params))
        try:
            try:
                r = self._http.post(f"{self.base_url}/webservice/rest/server.php", data=data)
            except httpx.TimeoutException:
                r = self._http.post(f"{self.base_url}/webservice/rest/server.php", data=data)  # one retry
            r.raise_for_status()
        except httpx.HTTPError as e:
            raise MoodleError(self._clean(f"HTTP error calling {wsfunction}: {type(e).__name__}: {e}")) from None
        try:
            js = r.json()
        except ValueError:
            raise MoodleError(f"{wsfunction}: non-JSON response: {self._clean(r.text[:300])}") from None
        if isinstance(js, dict) and "exception" in js:
            code = js.get("errorcode")
            raise MoodleError(f"{wsfunction}: {code}: {self._clean(str(js.get('message')))}", code)
        return js

    def site_info(self, refresh: bool = False) -> dict:
        if self._site_info is None or refresh:
            self._site_info = self.call("core_webservice_get_site_info")
        return self._site_info

    @property
    def userid(self) -> int:
        return int(self.site_info()["userid"])

    def has_function(self, name: str) -> bool:
        return any(f.get("name") == name for f in self.site_info().get("functions", []))

    # -- files -----------------------------------------------------------------
    def _ws_file_url(self, fileurl: str) -> str:
        url = fileurl
        if "/webservice/pluginfile.php" not in url and "/pluginfile.php" in url:
            url = url.replace("/pluginfile.php", "/webservice/pluginfile.php", 1)
        # drop any token= that might be embedded, keep other query args
        p = urlsplit(url)
        query = "&".join(q for q in p.query.split("&") if q and not q.startswith("token="))
        return urlunsplit((p.scheme, p.netloc, p.path, query, ""))

    def upload_draft(self, paths: list[Path]) -> int:
        """Upload files into one new draft area (webservice/upload.php); returns its itemid."""
        itemid = 0
        for path in paths:
            try:
                with open(path, "rb") as fh:
                    r = self._http.post(f"{self.base_url}/webservice/upload.php",
                                        data={"token": self._token, "filearea": "draft", "itemid": str(itemid)},
                                        files={"file_1": (path.name, fh)}, timeout=httpx.Timeout(600.0, connect=20.0))
                r.raise_for_status()
                js = r.json()
            except (httpx.HTTPError, ValueError) as e:
                raise MoodleError(self._clean(f"upload of {path.name} failed: {type(e).__name__}: {e}")) from None
            if isinstance(js, dict):
                raise MoodleError(f"upload of {path.name} failed: {self._clean(str(js.get('error') or js.get('message') or js))}",
                                  js.get("errorcode"))
            itemid = int(js[0]["itemid"])
        return itemid

    def download_to_temp(self, fileurl: str, tmp_dir: Path) -> tuple[Path, int, str]:
        """Download a Moodle file into tmp_dir. Returns (path, size, sha256)."""
        url = self._ws_file_url(fileurl)
        tmp_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix="dl-", suffix=".part", dir=tmp_dir)
        h = hashlib.sha256()
        size = 0
        try:
            with os.fdopen(fd, "wb") as fh:
                with self._http.stream("POST", url, data={"token": self._token}) as r:
                    r.raise_for_status()
                    ctype = r.headers.get("content-type", "")
                    if ctype.startswith("application/json"):
                        # Moodle reports WS file errors as JSON with HTTP 200
                        body = r.read()
                        try:
                            js = json.loads(body)
                        except ValueError:
                            js = None
                        if isinstance(js, dict) and ("exception" in js or "errorcode" in js or "error" in js):
                            msg = js.get("message") or js.get("error") or js.get("errorcode")
                            raise MoodleError(f"file download failed: {self._clean(str(msg))}", js.get("errorcode"))
                        chunks: Any = [body]
                    else:
                        chunks = r.iter_bytes(65536)
                    for chunk in chunks:
                        fh.write(chunk)
                        h.update(chunk)
                        size += len(chunk)
        except httpx.HTTPError as e:
            os.unlink(tmp_name)
            raise MoodleError(self._clean(f"download failed for {strip_query(url)}: {type(e).__name__}: {e}")) from None
        except BaseException:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise
        return Path(tmp_name), size, h.hexdigest()


def place_file_no_overwrite(tmp: Path, dest: Path) -> Path:
    """Move tmp to dest without ever replacing an existing file.

    If dest exists, a free name "stem (2).ext", "stem (3).ext", ... is used.
    Uses os.link which fails atomically if the target exists.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    candidate = dest
    n = 2
    while True:
        try:
            os.link(tmp, candidate)
            os.unlink(tmp)
            return candidate
        except FileExistsError:
            candidate = dest.with_name(f"{dest.stem} ({n}){dest.suffix}")
            n += 1
        except OSError:
            # cross-device or FS without hard links: fall back to exclusive create
            if candidate.exists():
                candidate = dest.with_name(f"{dest.stem} ({n}){dest.suffix}")
                n += 1
                continue
            with open(candidate, "xb") as out, open(tmp, "rb") as src:
                while chunk := src.read(1 << 20):
                    out.write(chunk)
            os.unlink(tmp)
            return candidate


def place_unless_identical(tmp: Path, dest: Path, size: int, digest: str) -> Path | None:
    """Place a downloaded temp file at dest (never overwriting). Returns None and drops
    the temp file when dest already holds identical content."""
    if dest.exists() and dest.stat().st_size == size and sha256_file(dest) == digest:
        tmp.unlink()
        return None
    return place_file_no_overwrite(tmp, dest)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()
