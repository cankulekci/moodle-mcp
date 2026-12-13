"""Thin Moodle Web Services REST client.

Only POST is used so the token travels in the request body, never in a URL
(URLs end up in logs and exception messages). The token is only ever sent to the
configured Moodle origin: web service calls do not follow redirects, and file
downloads follow a redirect to another host without the token.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import re
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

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
    try:  # source checkout without install metadata
        import tomllib

        with open(Path(__file__).resolve().parents[2] / "pyproject.toml", "rb") as fh:
            return str(tomllib.load(fh)["project"]["version"])
    except (OSError, KeyError, ValueError):
        return "unknown"


VERSION = _package_version()
USER_AGENT = f"moodle-mcp/{VERSION} (+local MCP server)"

# Seconds a read result may be reused. Everything else is fetched every time.
CACHE_TTL: dict[str, float] = {
    "core_enrol_get_users_courses": 300,
    "core_course_get_contents": 60,
    "mod_assign_get_assignments": 60,
    "core_group_get_course_user_groups": 600,
    "mod_forum_get_forums_by_courses": 120,
    "core_course_get_courses_by_field": 3600,
    "mod_page_get_pages_by_courses": 120,
    "mod_url_get_urls_by_courses": 120,
    "mod_book_get_books_by_courses": 300,
    "mod_quiz_get_quizzes_by_courses": 120,
}
_CACHE_MAX = 256
# Moodle names functions component_area_verb...: these verbs only read.
_READ_FN = re.compile(r"_(?:get|search|check|list|info|count|fetch)(?:_|$)")
_RETRY_STATUS = {429, 502, 503, 504}


class MoodleError(RuntimeError):
    def __init__(self, message: str, errorcode: str | None = None):
        super().__init__(message)
        self.errorcode = errorcode


def is_read_function(wsfunction: str) -> bool:
    """True when a repeated call cannot change anything on Moodle (safe to retry).

    Writes (save, submit, add, update, delete, mark, start, view...) carry no read verb."""
    return bool(_READ_FN.search(wsfunction))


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


def _origin(url: str) -> tuple[str, str]:
    p = urlsplit(url)
    return p.scheme.lower(), p.netloc.lower()


def _retry_after(r: httpx.Response | None, attempt: int) -> float:
    if r is not None:
        try:
            return min(10.0, max(0.0, float(r.headers.get("retry-after", ""))))
        except ValueError:
            pass
    return min(8.0, 0.5 * 3**attempt) * random.uniform(0.7, 1.3)


class MoodleClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        timeout: float = 60.0,
        token_provider: Callable[[], str | None] | None = None,
        transport: httpx.BaseTransport | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self._token = token
        self._seen_tokens = {token} if token else set()
        self._token_provider = token_provider
        self._http = httpx.Client(
            timeout=httpx.Timeout(timeout, connect=20.0),
            follow_redirects=False,
            headers={"User-Agent": USER_AGENT},
            transport=transport,
        )
        self._lock = threading.RLock()
        self._site_info: dict | None = None
        self._cache: OrderedDict[tuple[str, str], tuple[float, str]] = OrderedDict()
        self.max_retries = 2
        self.sleep: Callable[[float], None] = time.sleep  # tests replace it

    # -- helpers ---------------------------------------------------------------
    def _clean(self, text: str) -> str:
        for tok in self._seen_tokens:
            text = text.replace(tok, "***")
        return text

    def close(self) -> None:
        self._http.close()

    def invalidate(self, wsfunction: str | None = None) -> None:
        """Drop cached read results (all, or one function's)."""
        with self._lock:
            if wsfunction is None:
                self._cache.clear()
            else:
                for key in [k for k in self._cache if k[0] == wsfunction]:
                    del self._cache[key]

    def _refresh_token(self) -> bool:
        """Re-read the token (the user may have run moodle-mcp-token). True if it changed."""
        if self._token_provider is None:
            return False
        try:
            new = self._token_provider()
        except Exception:  # noqa: BLE001 - a broken lookup means "no new token"
            return False
        with self._lock:
            if not new or new == self._token:
                return False
            self._token = new
            self._seen_tokens.add(new)
            self._site_info = None
            self._cache.clear()
        return True

    def _post(self, wsfunction: str, data: dict[str, str]) -> httpx.Response:
        url = f"{self.base_url}/webservice/rest/server.php"
        reads = is_read_function(wsfunction)
        attempt = 0
        while True:
            r: httpx.Response | None = None
            try:
                r = self._http.post(url, data=data)
                if r.status_code not in _RETRY_STATUS:
                    return r
                error: Exception = httpx.HTTPStatusError(f"HTTP {r.status_code}", request=r.request, response=r)
                retry = reads
            except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                error, retry = e, True  # nothing reached Moodle: safe for any function
            except (httpx.TimeoutException, httpx.RemoteProtocolError, httpx.ReadError) as e:
                error, retry = e, reads  # a write may have happened: never repeat it
            except httpx.HTTPError as e:
                error, retry = e, False
            if not retry or attempt >= self.max_retries:
                raise MoodleError(self._clean(
                    f"HTTP error calling {wsfunction}: {type(error).__name__}: {error}"
                    + ("" if reads else " (not retried: this call changes data, check Moodle before trying again)")
                ), "httperror")
            self.sleep(_retry_after(r, attempt))
            attempt += 1

    def call(self, wsfunction: str, *, fresh: bool = False, **params: Any) -> Any:
        flat = flatten_params(params)
        ttl = CACHE_TTL.get(wsfunction)
        key = (wsfunction, json.dumps(flat, sort_keys=True))
        if ttl and not fresh:
            with self._lock:
                hit = self._cache.get(key)
                if hit and time.monotonic() - hit[0] < ttl:
                    return json.loads(hit[1])
        try:
            body = self._call_raw(wsfunction, flat)
        except MoodleError as e:
            if e.errorcode == "invalidtoken" and self._refresh_token():
                body = self._call_raw(wsfunction, flat)
            else:
                raise
        js = json.loads(body)
        if ttl:
            with self._lock:
                self._cache[key] = (time.monotonic(), body)
                self._cache.move_to_end(key)
                while len(self._cache) > _CACHE_MAX:
                    self._cache.popitem(last=False)
        return js

    def _call_raw(self, wsfunction: str, flat: dict[str, str]) -> str:
        data = {
            "wstoken": self._token, "wsfunction": wsfunction, "moodlewsrestformat": "json",
            # apply Moodle filters server-side: resolves multilang names (DE/EN) to the user's language
            "moodlewssettingfilter": "true", "moodlewssettingfileurl": "true",
        }
        data.update(flat)
        r = self._post(wsfunction, data)
        if r.is_redirect:
            where = urlsplit(r.headers.get("location", "")).netloc or "another page"
            raise MoodleError(
                f"{wsfunction}: Moodle answered with a redirect to {where} instead of data. "
                f"Check MOODLE_URL ({self.base_url}): it must be the site's root address.", "redirect")
        if r.status_code >= 400:
            raise MoodleError(f"HTTP error calling {wsfunction}: HTTP {r.status_code}", "httperror")
        try:
            js = r.json()
        except ValueError:
            raise MoodleError(f"{wsfunction}: non-JSON response: {self._clean(r.text[:300])}", "nonjson") from None
        if isinstance(js, dict) and "exception" in js:
            code = js.get("errorcode")
            raise MoodleError(f"{wsfunction}: {code}: {self._clean(str(js.get('message')))}", code)
        return r.text

    def site_info(self, refresh: bool = False) -> dict:
        with self._lock:
            info = None if refresh else self._site_info
        if info is None:
            info = self.call("core_webservice_get_site_info")
            with self._lock:
                self._site_info = info
        return info

    @property
    def userid(self) -> int:
        return int(self.site_info()["userid"])

    def has_function(self, name: str) -> bool:
        return any(f.get("name") == name for f in self.site_info().get("functions", []))

    # -- files -----------------------------------------------------------------
    def is_moodle_url(self, url: str) -> bool:
        """Same scheme, host and (sub-)path as the configured Moodle. Not a path with ".." or "."
        segments: the request would go to another path than the one checked here."""
        base = urlsplit(self.base_url)
        p = urlsplit(url)
        if (p.scheme.lower(), p.netloc.lower()) != (base.scheme.lower(), base.netloc.lower()):
            return False
        if any(segment in (".", "..") for segment in unquote(p.path).split("/")):
            return False
        return p.path.startswith(base.path.rstrip("/") + "/")

    def _ws_file_url(self, fileurl: str) -> str:
        url = (fileurl or "").strip()
        base = urlsplit(self.base_url)
        p = urlsplit(url)
        if p.scheme == "http" and base.scheme == "https" and p.netloc.lower() == base.netloc.lower():
            p = p._replace(scheme="https")  # misconfigured wwwroot: never send the token over http
        path = p.path
        m = re.search(r"/tokenpluginfile\.php/[^/]+/", path)
        if m:  # a per-user file token in the path: use the web service token instead
            path = path[: m.start()] + "/webservice/pluginfile.php/" + path[m.end():]
        elif "/webservice/pluginfile.php" not in path and "/pluginfile.php" in path:
            path = path.replace("/pluginfile.php", "/webservice/pluginfile.php", 1)
        query = "&".join(q for q in p.query.split("&") if q and not q.lower().startswith(("token=", "wstoken=")))
        url = urlunsplit((p.scheme, p.netloc, path, query, ""))
        if not self.is_moodle_url(url) or "/webservice/pluginfile.php/" not in path:
            raise MoodleError(
                f"refusing to send the Moodle token to {strip_query(url) or 'an empty URL'}: "
                f"file URLs must be {self.base_url}/webservice/pluginfile.php/...", "foreignurl")
        return url

    def upload_draft(self, paths: list[Path]) -> int:
        """Upload files into one new draft area (webservice/upload.php); returns its itemid."""
        itemid = 0
        for path in paths:
            try:
                with open(path, "rb") as fh:
                    r = self._http.post(f"{self.base_url}/webservice/upload.php",
                                        data={"token": self._token, "filearea": "draft", "itemid": str(itemid)},
                                        files={"file_1": (path.name, fh)}, timeout=httpx.Timeout(600.0, connect=20.0))
                if r.is_redirect:
                    raise MoodleError(f"upload of {path.name} failed: Moodle redirected the upload. Check MOODLE_URL.",
                                      "redirect")
                r.raise_for_status()
                js = r.json()
            except (httpx.HTTPError, ValueError) as e:
                raise MoodleError(self._clean(f"upload of {path.name} failed: {type(e).__name__}: {e}")) from None
            if isinstance(js, dict):
                raise MoodleError(f"upload of {path.name} failed: {self._clean(str(js.get('error') or js.get('message') or js))}",
                                  js.get("errorcode"))
            itemid = int(js[0]["itemid"])
        return itemid

    def _open_download(self, url: str) -> httpx.Response:
        """POST with the token on Moodle; a redirect elsewhere is followed by GET without it."""
        method, current, send_token = "POST", url, True
        for _ in range(6):
            req = self._http.build_request(method, current, data={"token": self._token} if send_token else None)
            r = self._http.send(req, stream=True)
            if not r.is_redirect:
                return r
            location = r.headers.get("location", "")
            r.close()
            if not location:
                break
            current = urljoin(current, location)
            if urlsplit(current).scheme not in ("https", "http"):
                break
            if self.is_moodle_url(current):
                method, send_token = "POST", True
            else:  # e.g. a pre-signed object-store URL: it carries its own credentials
                if urlsplit(current).scheme != "https":
                    raise MoodleError(f"file download redirected to insecure {strip_query(current)}", "redirect")
                method, send_token = "GET", False
        raise MoodleError(f"file download of {strip_query(url)} redirected too often", "redirect")

    def download_to_temp(self, fileurl: str, tmp_dir: Path, max_bytes: int | None = None) -> tuple[Path, int, str]:
        """Download a Moodle file into tmp_dir. Returns (path, size, sha256).

        Raises MoodleError for a URL outside this Moodle, a Moodle error body, or a file
        larger than max_bytes. The partial file is always removed on failure.
        """
        url = self._ws_file_url(fileurl)
        tmp_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix="dl-", suffix=".part", dir=tmp_dir)
        h = hashlib.sha256()
        size = 0
        ok = False
        try:
            with os.fdopen(fd, "wb") as fh:
                r = self._open_download(url)
                try:
                    if r.status_code >= 400:
                        raise MoodleError(f"download failed for {strip_query(url)}: HTTP {r.status_code}", "httperror")
                    length = r.headers.get("content-length", "")
                    if max_bytes is not None and length.isdigit() and int(length) > max_bytes:
                        raise MoodleError(f"file is {int(length) / 1e6:.1f} MB, over the {max_bytes / 1e6:.0f} MB limit",
                                          "toolarge")
                    if r.headers.get("content-type", "").startswith("application/json"):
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
                        size += len(chunk)
                        if max_bytes is not None and size > max_bytes:
                            raise MoodleError(f"file is over the {max_bytes / 1e6:.0f} MB limit", "toolarge")
                        fh.write(chunk)
                        h.update(chunk)
                finally:
                    r.close()
            ok = True
        except httpx.HTTPError as e:
            raise MoodleError(self._clean(f"download failed for {strip_query(url)}: {type(e).__name__}: {e}"),
                              "httperror") from None
        finally:
            if not ok:
                Path(tmp_name).unlink(missing_ok=True)
        return Path(tmp_name), size, h.hexdigest()


def _numbered(dest: Path, n: int) -> Path:
    return dest.with_name(f"{dest.stem.rstrip()} ({n}){dest.suffix}")


def place_file_no_overwrite(tmp: Path, dest: Path) -> Path:
    """Move tmp to dest without ever replacing an existing file.

    If dest exists, a free name "stem (2).ext", "stem (3).ext", ... is used.
    Uses os.link, which fails atomically if the target exists; without hard links,
    an exclusive create ("xb") gives the same guarantee.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    candidate = dest
    for n in range(2, 10_000):
        try:
            os.link(tmp, candidate)
        except FileExistsError:
            candidate = _numbered(dest, n)
            continue
        except OSError:
            # cross-device or a file system without hard links
            try:
                with open(candidate, "xb") as out, open(tmp, "rb") as src:
                    while chunk := src.read(1 << 20):
                        out.write(chunk)
            except FileExistsError:
                candidate = _numbered(dest, n)
                continue
        tmp.unlink(missing_ok=True)
        return candidate
    raise OSError(f"no free file name next to {dest}")


def identical_copy(dest: Path, size: int, digest: str) -> Path | None:
    """dest, or one of its "stem (2).ext", "stem (3).ext", ... copies, when it already holds
    exactly this content."""
    candidate = dest
    for n in range(2, 10_000):
        if not os.path.lexists(candidate):
            return None
        if candidate.is_file() and candidate.stat().st_size == size and sha256_file(candidate) == digest:
            return candidate
        candidate = _numbered(dest, n)
    return None


def place_unless_identical(tmp: Path, dest: Path, size: int, digest: str) -> Path | None:
    """Place a downloaded temp file at dest (never overwriting). Returns None and drops the
    temp file when dest, or a numbered copy an earlier call saved next to it, already holds
    identical content: repeating a download adds nothing."""
    if identical_copy(dest, size, digest):
        tmp.unlink(missing_ok=True)
        return None
    return place_file_no_overwrite(tmp, dest)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()
