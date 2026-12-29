"""The ActivityWatch provider facade: modes, detection, and the install offer."""

import os

import pytest

from system_sl.services import aw_binaries, aw_daemon, aw_provider


@pytest.fixture
def daemon(tmp_path, monkeypatch):
    config = tmp_path / "config" / "system-sl"
    monkeypatch.setattr(aw_daemon, "CONFIG_DIR", config)
    monkeypatch.setattr(aw_daemon, "SETTINGS_FILE", config / "aw_settings.json")
    monkeypatch.setattr(aw_daemon, "PID_FILE", config / "aw_daemon.pid")
    monkeypatch.setattr(aw_daemon, "LOCK_FILE", config / "aw_daemon.lock")
    return aw_daemon


def _fake_executables(bin_dir):
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in aw_binaries.BINARY_NAMES:
        path = bin_dir / name
        path.write_text("#!/bin/sh\n", encoding="utf-8")
        path.chmod(0o755)


class _FakeResponse:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_resolve_mode_legacy_defaults():
    assert aw_provider.resolve_mode({}) == "managed"
    assert aw_provider.resolve_mode({"enabled": True}) == "managed"
    assert aw_provider.resolve_mode({"enabled": False}) == "off"
    assert aw_provider.resolve_mode({"mode": "external"}) == "external"
    assert aw_provider.resolve_mode({"mode": "managed", "enabled": False}) == "managed"
    assert aw_provider.resolve_mode({"mode": "bogus", "enabled": False}) == "off"


def test_get_provider_by_mode(daemon):
    assert isinstance(aw_provider.get_provider({}), aw_provider.ManagedProvider)
    assert isinstance(
        aw_provider.get_provider({"mode": "external"}), aw_provider.ExternalProvider
    )
    assert isinstance(aw_provider.get_provider({"mode": "off"}), aw_provider.OffProvider)
    external = aw_provider.get_provider(
        {"mode": "external", "external_url": "http://nas:5600/"}
    )
    assert external.base_url == "http://nas:5600"


def test_set_aw_mode_persists(daemon):
    aw_provider.set_aw_mode("external", "http://nas:5600/", enabled=True)
    settings = aw_daemon.load_aw_settings()
    assert settings["mode"] == "external"
    assert settings["external_url"] == "http://nas:5600"
    assert settings["enabled"] is True
    with pytest.raises(ValueError):
        aw_provider.set_aw_mode("bogus")


def test_managed_enable_delegates_to_daemon(daemon, monkeypatch):
    calls = []
    monkeypatch.setattr(
        aw_daemon, "enable_activitywatch", lambda: calls.append(True) or ""
    )
    aw_provider.ManagedProvider().enable()
    assert calls == [True]
    settings = aw_daemon.load_aw_settings()
    assert settings["mode"] == "managed"
    assert settings["enabled"] is True


def test_external_enable_touches_no_processes(daemon, monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("external provider must not manage processes")

    monkeypatch.setattr(aw_daemon, "enable_activitywatch", boom)
    monkeypatch.setattr(aw_daemon, "disable_activitywatch", boom)
    provider = aw_provider.ExternalProvider("http://127.0.0.1:5600")
    provider.enable()
    assert provider.is_enabled() is True
    provider.disable()
    assert provider.is_enabled() is False
    assert aw_daemon.load_aw_settings()["mode"] == "external"


def test_probe_server(monkeypatch):
    monkeypatch.setattr(
        aw_provider.urllib.request, "urlopen", lambda *a, **k: _FakeResponse()
    )
    assert aw_provider.probe_server("http://127.0.0.1:5600") is True

    def refuse(*args, **kwargs):
        raise OSError("refused")

    monkeypatch.setattr(aw_provider.urllib.request, "urlopen", refuse)
    assert aw_provider.probe_server("http://127.0.0.1:5600") is False


def test_detect_aw_nothing_found(daemon, tmp_path, monkeypatch):
    monkeypatch.setattr(aw_binaries, "installed_bin_dir", lambda: tmp_path / "bin")
    monkeypatch.setattr(aw_daemon, "is_aw_server_alive", lambda port=None: False)
    monkeypatch.setattr(aw_provider, "probe_server", lambda url, timeout=1.0: False)
    monkeypatch.setattr(aw_provider.shutil, "which", lambda name: None)
    detection = aw_provider.detect_aw({})
    assert detection.server_running is False
    assert detection.managed_installed is False
    assert detection.system_binary is None
    assert detection.has_anything is False


def test_detect_aw_managed_and_system(daemon, tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    _fake_executables(bin_dir)
    monkeypatch.setattr(aw_binaries, "installed_bin_dir", lambda: bin_dir)
    monkeypatch.setattr(aw_daemon, "is_aw_server_alive", lambda port=None: True)
    monkeypatch.setattr(
        aw_provider.shutil, "which", lambda name: "/usr/bin/aw-server-rust"
    )
    detection = aw_provider.detect_aw({})
    assert detection.managed_installed is True
    assert detection.server_running is True
    assert detection.system_binary == "/usr/bin/aw-server-rust"
    assert detection.has_anything is True
    assert os.access(bin_dir / "aw-server-rust", os.X_OK)


def test_detect_aw_adopts_upstream_on_default_port(daemon, tmp_path, monkeypatch):
    monkeypatch.setattr(aw_binaries, "installed_bin_dir", lambda: tmp_path / "bin")
    monkeypatch.setattr(aw_daemon, "is_aw_server_alive", lambda port=None: False)
    monkeypatch.setattr(
        aw_provider,
        "probe_server",
        lambda url, timeout=1.0: url == aw_provider.DEFAULT_EXTERNAL_URL,
    )
    monkeypatch.setattr(aw_provider.shutil, "which", lambda name: None)
    detection = aw_provider.detect_aw({})
    assert detection.server_running is True
    assert detection.server_url == aw_provider.DEFAULT_EXTERNAL_URL
    assert detection.has_anything is True


def test_should_offer_install_conditions(daemon):
    nothing = aw_provider.Detection(False, False, None, "managed")
    something = aw_provider.Detection(False, True, None, "managed")
    assert aw_provider.should_offer_install({}, nothing, supported=True) is True
    assert aw_provider.should_offer_install({}, nothing, supported=False) is False
    assert aw_provider.should_offer_install({}, something, supported=True) is False
    assert (
        aw_provider.should_offer_install(
            {"install_prompt_dismissed": True}, nothing, supported=True
        )
        is False
    )
    assert (
        aw_provider.should_offer_install({"mode": "external"}, nothing, supported=True)
        is False
    )


def test_mark_dismissed_persists(daemon):
    aw_provider.mark_install_prompt_dismissed()
    assert aw_daemon.load_aw_settings()["install_prompt_dismissed"] is True

def test_windows_managed_layout_detection(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    for name, component in aw_binaries.WINDOWS_COMPONENTS.items():
        path = bin_dir / component / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"MZ")
    monkeypatch.setattr(aw_binaries.sys, "platform", "win32")
    monkeypatch.setattr(aw_binaries, "installed_bin_dir", lambda: bin_dir)
    assert aw_provider._managed_installed() is True

    (bin_dir / "aw-watcher-afk" / "aw-watcher-afk.exe").unlink()
    assert aw_provider._managed_installed() is False


def test_windows_find_system_binary_checks_exe_names(monkeypatch):
    calls = []
    monkeypatch.setattr(aw_binaries.sys, "platform", "win32")

    def fake_which(name):
        calls.append(name)
        if name == "aw-server-rust.exe":
            return r"C:\Tools\aw-server-rust.exe"
        return None

    monkeypatch.setattr(aw_provider.shutil, "which", fake_which)
    assert aw_provider.find_system_binary() == r"C:\Tools\aw-server-rust.exe"
    assert calls == ["aw-server-rust.exe"]
