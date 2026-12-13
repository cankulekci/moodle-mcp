"""Every test runs against throwaway folders: no real token, Keychain, .env, sync.toml or course folder."""

import pytest

from moodle_mcp import app, config, sync

_ENV = ("MOODLE_TOKEN", "MOODLE_URL", "MOODLE_COURSES_DIR", "MOODLE_DERS_DIR", "MOODLE_EXTRA_DIRS",
        "MOODLE_ALLOW_HTTP", "MOODLE_TIMEZONE", "MOODLE_SYNC_CONFIG", "MOODLE_LAYOUT", "LC_ALL", "LANG")


@pytest.fixture(autouse=True)
def isolated(tmp_path_factory, monkeypatch):
    home = tmp_path_factory.mktemp("home")
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MOODLE_STATE_DIR", str(home / "state"))
    monkeypatch.setenv("MOODLE_CACHE_DIR", str(home / "cache"))
    monkeypatch.setenv("MOODLE_COURSES_DIR", str(home / "courses"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "config"))
    # never the checkout's .env, never the user's Keychain
    monkeypatch.setattr(config, "project_env_path", lambda: None)
    monkeypatch.setattr(config, "keychain_get", lambda account: None)
    monkeypatch.setattr(sync, "CONFIG_PATH", home / "config" / "moodle-mcp" / "sync.toml")
    monkeypatch.setattr(sync, "_USER_ABBREV", None)
    monkeypatch.setattr(app, "_client", None)
    return home
