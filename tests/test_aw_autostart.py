"""The systemd user unit and XDG fallback that start the tracker at login."""

import pytest

from system_sl.utils import aw_autostart


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(
        aw_autostart, "command_args", lambda: ["/opt/system-sl/AppRun", "--aw-bg"]
    )
    monkeypatch.setattr(aw_autostart, "daemon_reload", lambda: None)
    monkeypatch.setattr(aw_autostart, "_systemctl", lambda *args, **kwargs: None)
    return tmp_path / "config"


def test_quote_systemd_arg_handles_spaces_and_specifiers():
    assert aw_autostart.quote_systemd_arg("/usr/bin/system-sl") == "/usr/bin/system-sl"
    assert aw_autostart.quote_systemd_arg("/tmp/a b") == '"/tmp/a b"'
    assert aw_autostart.quote_systemd_arg("/tmp/100%") == '"/tmp/100%%"'
    assert aw_autostart.quote_systemd_arg("/tmp/$HOME") == '"/tmp/$$HOME"'
    assert aw_autostart.quote_systemd_arg('a"b') == '"a\\"b"'


def test_unit_content_points_at_default_target(config):
    content = aw_autostart.unit_content(["/opt/system-sl", "--aw-bg"])
    assert "ExecStart=/opt/system-sl --aw-bg" in content
    assert "WantedBy=default.target" in content
    assert "graphical-session.target" not in content
    assert "Restart=on-failure" in content


def test_systemd_sync_writes_unit_and_wants_link(config, monkeypatch):
    monkeypatch.setattr(aw_autostart, "systemd_user_available", lambda: True)
    monkeypatch.setattr(aw_autostart, "_xdg_desktop_supported", lambda session=None: True)

    assert aw_autostart.sync(True) == "systemd-user"
    assert aw_autostart.unit_path().is_file()
    assert aw_autostart.wants_link().is_symlink()
    assert aw_autostart.wants_link().resolve() == aw_autostart.unit_path().resolve()
    assert not aw_autostart.xdg_entry_path().exists()
    assert aw_autostart.is_enabled()
    assert aw_autostart.mechanism() == "systemd-user"


def test_systemd_sync_removes_a_stale_xdg_entry(config, monkeypatch):
    monkeypatch.setattr(aw_autostart, "systemd_user_available", lambda: True)
    aw_autostart.xdg_entry_path().parent.mkdir(parents=True, exist_ok=True)
    aw_autostart.xdg_entry_path().write_text("[Desktop Entry]\n")

    aw_autostart.sync(True)
    assert not aw_autostart.xdg_entry_path().exists()


def test_xdg_fallback_for_non_systemd_desktops(config, monkeypatch):
    monkeypatch.setattr(aw_autostart, "systemd_user_available", lambda: False)
    monkeypatch.setattr(aw_autostart, "_xdg_desktop_supported", lambda session=None: True)

    assert aw_autostart.sync(True) == "xdg-autostart"
    entry = aw_autostart.xdg_entry_path()
    assert entry.is_file()
    text = entry.read_text()
    assert "--aw-bg" in text
    assert aw_autostart.is_enabled()
    assert aw_autostart.mechanism() == "xdg-autostart"

    assert aw_autostart.sync(False) == "disabled"
    assert not entry.exists()


def test_wlroots_without_systemd_needs_manual_autostart(config, monkeypatch):
    monkeypatch.setattr(aw_autostart, "systemd_user_available", lambda: False)
    monkeypatch.setattr(aw_autostart, "_xdg_desktop_supported", lambda session=None: False)

    assert aw_autostart.sync(True) == "manual"
    assert not aw_autostart.unit_path().exists()
    assert not aw_autostart.xdg_entry_path().exists()
    assert aw_autostart.mechanism() == "manual"


def test_disable_removes_every_mechanism(config, monkeypatch):
    monkeypatch.setattr(aw_autostart, "systemd_user_available", lambda: True)
    aw_autostart.sync(True)
    assert aw_autostart.unit_path().is_file()

    aw_autostart.disable()
    assert not aw_autostart.unit_path().exists()
    assert not aw_autostart.wants_link().exists()
    assert not aw_autostart.xdg_entry_path().exists()
    assert not aw_autostart.is_enabled()


def test_repair_paths_rewrites_a_moved_application(config, monkeypatch):
    monkeypatch.setattr(aw_autostart, "systemd_user_available", lambda: True)
    aw_autostart.sync(True)
    assert "/opt/system-sl/AppRun" in aw_autostart.unit_path().read_text()

    monkeypatch.setattr(
        aw_autostart, "command_args", lambda: ["/home/me/Apps/SL.AppImage", "--aw-bg"]
    )
    aw_autostart.repair_paths()
    text = aw_autostart.unit_path().read_text()
    assert "/home/me/Apps/SL.AppImage" in text
    assert "AppRun" not in text


def test_repair_paths_updates_an_xdg_entry(config, monkeypatch):
    monkeypatch.setattr(aw_autostart, "systemd_user_available", lambda: False)
    monkeypatch.setattr(aw_autostart, "_xdg_desktop_supported", lambda session=None: True)
    aw_autostart.sync(True)

    monkeypatch.setattr(
        aw_autostart.CrossPlatformAutostart,
        "_get_exec_args",
        lambda self: ["/home/me/Apps/SL.AppImage", "--aw-bg"],
    )
    aw_autostart.repair_paths()
    assert "/home/me/Apps/SL.AppImage" in aw_autostart.xdg_entry_path().read_text()
