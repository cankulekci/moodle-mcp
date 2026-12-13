"""MoodleClient against a fake HTTP transport: retries, redirects, file URLs, size caps, tokens, cache."""

import json
from urllib.parse import parse_qs

import httpx
import pytest

from moodle_mcp.client import MoodleClient, MoodleError, is_read_function

BASE = "https://moodle.example.org"
REST = f"{BASE}/webservice/rest/server.php"


def form(request: httpx.Request) -> dict:
    return {k: v[0] for k, v in parse_qs(request.content.decode()).items()}


def make(handler, **kw) -> MoodleClient:
    c = MoodleClient(BASE, "tok123", transport=httpx.MockTransport(handler), **kw)
    c.sleep = lambda s: None
    return c


def ok(data) -> httpx.Response:
    return httpx.Response(200, json=data)


def test_read_verbs():
    for fn in ("core_course_get_contents", "core_webservice_get_site_info", "mod_vpl_info",
               "message_popup_get_unread_popup_notification_count", "tool_mobile_check_x"):
        assert is_read_function(fn), fn
    for fn in ("mod_assign_save_submission", "mod_assign_submit_for_grading", "mod_forum_add_discussion_post",
               "core_message_mark_all_notifications_as_read", "mod_quiz_start_attempt", "mod_page_view_page"):
        assert not is_read_function(fn), fn


def test_read_call_retries_after_busy_server():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(503) if len(seen) < 3 else ok({"x": 1})

    assert make(handler).call("core_course_get_contents", courseid=1) == {"x": 1}
    assert len(seen) == 3


def test_write_is_never_repeated():
    seen = []

    def busy(request):
        seen.append(request)
        return httpx.Response(503)

    with pytest.raises(MoodleError) as e:
        make(busy).call("mod_assign_save_submission", assignmentid=1)
    assert len(seen) == 1 and e.value.errorcode == "httperror" and "not retried" in str(e.value)

    seen.clear()

    def timeout(request):
        seen.append(request)
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(MoodleError):
        make(timeout).call("mod_forum_add_discussion_post", postid=1)
    assert len(seen) == 1
    seen.clear()
    with pytest.raises(MoodleError):
        make(timeout).call("core_course_get_contents", courseid=1)
    assert len(seen) == 3  # a read may be repeated


def test_connect_error_is_retried_even_for_writes():
    seen = []

    def handler(request):
        seen.append(request)
        if len(seen) == 1:
            raise httpx.ConnectError("no route", request=request)
        return ok([])

    assert make(handler).call("mod_assign_save_submission", assignmentid=1) == []
    assert len(seen) == 2


def test_redirect_and_moodle_errors_never_show_the_token():
    def redirect(request):
        return httpx.Response(303, headers={"location": "https://sso.example.org/login"})

    with pytest.raises(MoodleError) as e:
        make(redirect).call("core_webservice_get_site_info")
    assert e.value.errorcode == "redirect" and "sso.example.org" in str(e.value)

    def failing(request):
        return ok({"exception": "x", "errorcode": "invalidparameter", "message": "bad value tok123"})

    with pytest.raises(MoodleError) as e:
        make(failing).call("core_course_get_contents", courseid=1)
    assert e.value.errorcode == "invalidparameter" and "tok123" not in str(e.value)


def test_new_token_is_picked_up_without_restart():
    tokens = []

    def handler(request):
        tok = form(request)["wstoken"]
        tokens.append(tok)
        if tok == "tok123":
            return ok({"exception": "x", "errorcode": "invalidtoken", "message": "Invalid token"})
        return ok({"userid": 5})

    c = make(handler, token_provider=lambda: "tok456")
    assert c.call("core_webservice_get_site_info") == {"userid": 5}
    assert tokens == ["tok123", "tok456"]


def test_cache_ttl_fresh_and_invalidate():
    seen = []

    def handler(request):
        seen.append(form(request)["wsfunction"])
        return ok([{"id": 1, "modules": []}])

    c = make(handler)
    first = c.call("core_course_get_contents", courseid=1)
    first[0]["id"] = 99  # callers may change results: the cache keeps its own copy
    assert c.call("core_course_get_contents", courseid=1)[0]["id"] == 1
    assert len(seen) == 1
    c.call("core_course_get_contents", courseid=2)
    c.call("core_course_get_contents", courseid=1, fresh=True)
    assert len(seen) == 3
    c.invalidate("core_course_get_contents")
    c.call("core_course_get_contents", courseid=1)
    assert len(seen) == 4
    c.call("mod_assign_get_submission_status", assignid=1)
    c.call("mod_assign_get_submission_status", assignid=1)
    assert len(seen) == 6  # not cached: status changes when the user submits


def test_file_urls_only_go_to_this_moodle():
    c = make(lambda r: ok({}))
    ws = c._ws_file_url
    assert ws(f"{BASE}/pluginfile.php/12/mod_resource/content/3/a.pdf?forcedownload=1") == \
        f"{BASE}/webservice/pluginfile.php/12/mod_resource/content/3/a.pdf?forcedownload=1"
    assert ws(f"{BASE}/tokenpluginfile.php/abcdef/12/f.pdf") == f"{BASE}/webservice/pluginfile.php/12/f.pdf"
    assert ws("http://moodle.example.org/webservice/pluginfile.php/1/f.pdf?token=zzz").startswith("https://")
    assert "token=" not in ws(f"{BASE}/webservice/pluginfile.php/1/f.pdf?token=zzz&x=1")
    for bad in ("https://evil.example.com/webservice/pluginfile.php/1/f.pdf",
                "https://moodle.example.org.evil.com/webservice/pluginfile.php/1/f.pdf",
                f"{BASE}/pluginfile.php/../admin/x", f"{BASE}/webservice/pluginfile.php/1/%2E%2e/%2e%2e/admin/x",
                f"{BASE}/course/view.php?id=1", ""):
        with pytest.raises(MoodleError) as e:
            ws(bad)
        assert e.value.errorcode == "foreignurl"
    sub = MoodleClient("https://uni.example.org/moodle", "t", transport=httpx.MockTransport(lambda r: ok({})))
    for bad in ("https://uni.example.org/other/webservice/pluginfile.php/1/f.pdf",
                "https://uni.example.org/moodle/webservice/pluginfile.php/../../../other/app"):  # leaves /moodle/
        with pytest.raises(MoodleError):
            sub._ws_file_url(bad)
    assert sub._ws_file_url("https://uni.example.org/moodle/pluginfile.php/1/a..b/f.pdf").endswith("/1/a..b/f.pdf")


def test_download_posts_the_token_and_returns_digest(tmp_path):
    def handler(request):
        assert request.method == "POST" and "tok123" not in str(request.url)
        assert form(request)["token"] == "tok123"
        return httpx.Response(200, content=b"%PDF-1.4 data", headers={"content-type": "application/pdf"})

    path, size, digest = make(handler).download_to_temp(f"{BASE}/pluginfile.php/1/f.pdf", tmp_path)
    assert path.read_bytes() == b"%PDF-1.4 data" and size == 13 and len(digest) == 64


def test_download_size_caps_and_cleanup(tmp_path):
    big = make(lambda r: httpx.Response(200, content=b"x" * 100))
    with pytest.raises(MoodleError) as e:
        big.download_to_temp(f"{BASE}/pluginfile.php/1/f.bin", tmp_path, max_bytes=10)
    assert e.value.errorcode == "toolarge"

    def chunked(request):  # no Content-Length: the cap applies while streaming
        return httpx.Response(200, content=iter([b"y" * 8] * 10))

    with pytest.raises(MoodleError) as e:
        make(chunked).download_to_temp(f"{BASE}/pluginfile.php/1/f.bin", tmp_path, max_bytes=20)
    assert e.value.errorcode == "toolarge"

    def json_error(request):
        return httpx.Response(200, json={"error": "No access", "errorcode": "nopermissions"})

    with pytest.raises(MoodleError) as e:
        make(json_error).download_to_temp(f"{BASE}/pluginfile.php/1/f.bin", tmp_path)
    assert e.value.errorcode == "nopermissions"
    assert list(tmp_path.iterdir()) == []  # partial files are always removed


def test_download_redirect_elsewhere_drops_the_token(tmp_path):
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.host == "moodle.example.org":
            return httpx.Response(302, headers={"location": "https://store.example.net/obj?sig=abc"})
        assert request.method == "GET" and b"tok123" not in request.content
        return httpx.Response(200, content=b"data")

    path, size, _ = make(handler).download_to_temp(f"{BASE}/pluginfile.php/1/f.pdf", tmp_path)
    assert size == 4 and len(seen) == 2

    def insecure(request):
        return httpx.Response(302, headers={"location": "http://store.example.net/obj"})

    with pytest.raises(MoodleError) as e:
        make(insecure).download_to_temp(f"{BASE}/pluginfile.php/1/f.pdf", tmp_path)
    assert e.value.errorcode == "redirect"


def test_cache_is_bounded():
    from moodle_mcp import client as client_mod

    c = make(lambda r: ok({"n": json.loads(json.dumps(form(r)))}))
    for i in range(client_mod._CACHE_MAX + 20):
        c.call("core_course_get_contents", courseid=i)
    assert len(c._cache) == client_mod._CACHE_MAX
