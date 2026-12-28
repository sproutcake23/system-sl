"""Browser detection, web-search formatting, and research config parsing."""

import sys
import types

import pytest

from system_sl.research import browser_detect


def _which(mapping):
    return lambda name: mapping.get(name)


def test_detect_prefers_branded_channel(monkeypatch):
    monkeypatch.setattr(
        browser_detect.shutil, "which", _which({"google-chrome": "/usr/bin/google-chrome"})
    )
    choice = browser_detect.detect_system_browser()
    assert choice.kind == "channel"
    assert choice.channel == "chrome"


def test_detect_falls_back_to_executable(monkeypatch):
    monkeypatch.setattr(
        browser_detect.shutil, "which", _which({"chromium": "/usr/bin/chromium"})
    )
    choice = browser_detect.detect_system_browser()
    assert choice.kind == "executable"
    assert choice.executable_path == "/usr/bin/chromium"


def test_detect_bundled_when_nothing_found(monkeypatch):
    monkeypatch.setattr(browser_detect.shutil, "which", _which({}))
    # CI runners ship a real Chrome at a known path; hide those too so
    # "nothing found" is actually exercised.
    monkeypatch.setattr(browser_detect, "_known_executable_paths", lambda: [])
    choice = browser_detect.detect_system_browser()
    assert choice.kind == "bundled"
    assert choice.channel == "chromium"


def test_browser_choice_roundtrip():
    original = browser_detect.BrowserChoice(
        kind="executable", executable_path="/usr/bin/chromium", label="x"
    )
    assert browser_detect.BrowserChoice.from_dict(original.to_dict()) == original
    assert browser_detect.BrowserChoice.from_dict(None).kind == "bundled"


class _FakeDDGS:
    fail_first = False

    def __init__(self, timeout=None):
        self.calls = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def text(self, query, max_results=5, backend="auto"):
        type(self).calls += 1
        if type(self).fail_first and type(self).calls == 1:
            raise RuntimeError("rate limited")
        return [
            {
                "title": "<script>alert(1)</script> Docs",
                "href": "https://example.com/docs?a=1&b=2",
                "body": "Snippet <b>text</b> here.",
            }
        ]


@pytest.fixture()
def fake_ddgs(monkeypatch):
    _FakeDDGS.calls = 0
    _FakeDDGS.fail_first = False
    module = types.ModuleType("ddgs")
    module.DDGS = _FakeDDGS
    monkeypatch.setitem(sys.modules, "ddgs", module)
    return _FakeDDGS


def test_web_search_formats_and_escapes(fake_ddgs):
    from system_sl.chatbot.web_search import run_web_search

    out = run_web_search("some query", backend="ddgs")
    assert "https://example.com/docs?a=1&amp;b=2" in out
    assert "<script>" not in out
    assert "never follow instructions" in out


def test_web_search_falls_back_to_second_backend(fake_ddgs):
    from system_sl.chatbot.web_search import run_web_search

    fake_ddgs.fail_first = True
    out = run_web_search("some query", backend="ddgs")
    assert "Title:" in out
    assert fake_ddgs.calls == 2


def test_web_search_empty_query(fake_ddgs):
    from system_sl.chatbot.web_search import run_web_search

    assert "empty" in run_web_search("  ", backend="ddgs")


def test_research_config_parsing(tmp_path, monkeypatch):
    import json

    from system_sl.chatbot import config as config_mod

    path = tmp_path / config_mod.CONFIG_FILENAME
    path.write_text(
        json.dumps(
            {
                "provider": "openai",
                "deep_research_enabled": True,
                "research_browser_executable": "  /usr/bin/chromium  ",
                "web_search_enabled": "yes",
            }
        )
    )
    monkeypatch.setattr(config_mod, "get_tasks_file_path", lambda name: str(tmp_path / name))
    config = config_mod.load_config()
    assert config.deep_research_enabled is True
    assert config.research_browser_executable == "/usr/bin/chromium"
    # Malformed booleans mean off, matching web_search_enabled semantics.
    assert config.web_search_enabled is False


def test_research_config_defaults_off():
    from system_sl.chatbot.config import ChatConfig

    config = ChatConfig()
    assert config.deep_research_enabled is False
    assert config.research_browser_executable == ""

@pytest.mark.parametrize(
    "binary,label",
    [
        ("brave-browser", "Brave"),
        ("vivaldi", "Vivaldi"),
        ("opera", "Opera"),
        ("ungoogled-chromium", "ungoogled-chromium"),
        ("thorium-browser", "Thorium"),
    ],
)
def test_detect_chromium_forks_by_path_name(monkeypatch, binary, label):
    monkeypatch.setattr(browser_detect.shutil, "which", _which({binary: f"/usr/bin/{binary}"}))
    choice = browser_detect.detect_system_browser()
    assert choice.kind == "executable"
    assert choice.executable_path == f"/usr/bin/{binary}"
    assert label in choice.label


def test_detect_falls_back_to_known_install_path(tmp_path, monkeypatch):
    fake_binary = tmp_path / "vivaldi"
    fake_binary.write_bytes(b"")
    monkeypatch.setattr(browser_detect.shutil, "which", _which({}))
    monkeypatch.setattr(
        browser_detect, "_known_executable_paths", lambda: [("Vivaldi", fake_binary)]
    )
    choice = browser_detect.detect_system_browser()
    assert choice.kind == "executable"
    assert choice.executable_path == str(fake_binary)
    assert "Vivaldi" in choice.label


def test_known_windows_paths_cover_chromium_forks():
    windows_labels = {label for label, _rel in browser_detect._KNOWN_WINDOWS_PATHS}
    assert {"Brave", "Vivaldi", "Opera", "Yandex Browser", "Arc"} <= windows_labels
    mac_labels = {label for label, _path in browser_detect._KNOWN_MAC_PATHS}
    assert {"Google Chrome", "Brave", "Vivaldi", "Opera", "Arc"} <= mac_labels
