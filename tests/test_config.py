"""Token lookup, URL safety and path confinement."""

import os
import stat

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from moodle_mcp import app, config


def test_env_token_belongs_to_its_site(monkeypatch):
    monkeypatch.setenv("MOODLE_URL", "https://a.example.org")
    monkeypatch.setenv("MOODLE_TOKEN", "envtoken")
    assert config.find_token("https://a.example.org/")[0] == "envtoken"
    assert config.find_token("a.example.org")[0] == "envtoken"
    assert config.find_token("https://b.example.org") == (None, "not found")


def test_keychain_is_looked_up_per_host(monkeypatch):
    asked = []
    monkeypatch.setattr(config, "keychain_get", lambda account: asked.append(account) or "kc")
    assert config.find_token("https://moodle.example.org/moodle")[0] == "kc"
    assert asked == ["moodle.example.org"]


def test_user_dotenv_is_reread_when_it_changes(isolated):
    path = config.user_env_path()
    path.parent.mkdir(parents=True)
    path.write_text("MOODLE_URL=https://m.example.org\nMOODLE_TOKEN=first\n")
    assert config.find_token("https://m.example.org") == ("first", str(path))
    path.write_text("MOODLE_URL=https://m.example.org\nMOODLE_TOKEN=second-token\n")
    assert config.find_token("https://m.example.org")[0] == "second-token"
    assert config.find_token("https://other.example.org")[0] is None


def test_save_and_forget_dotenv_token(isolated):
    path = config.save_dotenv_token("m.example.org/my/", "abc123")
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert "MOODLE_URL=https://m.example.org" in path.read_text()
    assert config.find_token("https://m.example.org")[0] == "abc123"
    assert config.forget_dotenv_token("https://m.example.org") == [path]
    assert "MOODLE_TOKEN" not in path.read_text() and "MOODLE_URL" in path.read_text()


def test_check_url(monkeypatch):
    assert config.check_url("https://m.example.org") == "https://m.example.org"
    assert config.check_url("http://localhost:8080")
    for bad in ("http://m.example.org", "ftp://m.example.org", "https://user:pw@m.example.org", "https://"):
        with pytest.raises(config.ConfigError):
            config.check_url(bad)
    monkeypatch.setenv("MOODLE_ALLOW_HTTP", "1")
    assert config.check_url("http://m.example.org")


def test_normalize_url():
    assert config.normalize_url("moodle.example.org/my/") == "https://moodle.example.org"
    assert config.normalize_url("https://Uni.Example.org/moodle/login/index.php") == "https://uni.example.org/moodle"
    assert config.normalize_url("") == config.DEFAULT_URL


def test_courses_dir_default_and_legacy(monkeypatch, tmp_path):
    monkeypatch.delenv("MOODLE_COURSES_DIR")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert config.courses_dir() == tmp_path / "Moodle"
    (tmp_path / "Downloads" / "Ders").mkdir(parents=True)
    assert config.courses_dir() == tmp_path / "Downloads" / "Ders"


def test_resolve_local_stays_inside(isolated, monkeypatch, tmp_path):
    root = config.courses_dir()
    (root / "GdI").mkdir(parents=True)
    assert app.resolve_local("GdI") == (root / "GdI").resolve()
    assert app.resolve_local(None) == root.resolve()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside)
    for bad in ("../x", str(outside), "link", ".git", "GdI/.env", "/etc"):
        with pytest.raises(ToolError):
            app.resolve_local(bad)
    monkeypatch.setenv("MOODLE_EXTRA_DIRS", str(outside))
    assert app.resolve_local(str(outside)) == outside.resolve()


def test_write_private_text_is_atomic_and_private(tmp_path):
    p = tmp_path / "d" / "state.json"
    config.write_private_text(p, "one")
    config.write_private_text(p, "two")
    assert p.read_text() == "two" and stat.S_IMODE(os.stat(p).st_mode) == 0o600
    assert [x.name for x in p.parent.iterdir()] == ["state.json"]
