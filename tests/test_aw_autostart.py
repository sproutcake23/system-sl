"""The systemd user unit and XDG fallback that start the tracker at login."""

import pytest

from system_sl.utils import autostart as autostart_module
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


def test_repair_paths_reports_whether_it_changed(config, monkeypatch):
    monkeypatch.setattr(aw_autostart, "systemd_user_available", lambda: True)
    aw_autostart.sync(True)
    # Same executable: nothing to repair.
    assert aw_autostart.repair_paths() is False

    monkeypatch.setattr(
        aw_autostart, "command_args", lambda: ["/home/me/Apps/SL.AppImage", "--aw-bg"]
    )
    assert aw_autostart.repair_paths() is True


def test_restart_now_restarts_the_systemd_unit(config, monkeypatch):
    calls = []

    class _Result:
        returncode = 0

    def fake_systemctl(*args, **kwargs):
        calls.append(args)
        return _Result()

    monkeypatch.setattr(aw_autostart, "systemd_user_available", lambda: True)
    aw_autostart.sync(True)
    monkeypatch.setattr(aw_autostart, "_systemctl", fake_systemctl)

    assert aw_autostart.restart_now() is True
    assert ("restart", "--no-block", aw_autostart.UNIT_NAME) in calls


def test_restart_now_respawns_without_systemd(config, monkeypatch):
    monkeypatch.setattr(aw_autostart, "systemd_user_available", lambda: False)
    monkeypatch.setattr(aw_autostart, "_xdg_desktop_supported", lambda session=None: True)
    aw_autostart.sync(True)  # XDG entry only, so no unit to restart

    stopped = []
    monkeypatch.setattr(
        "system_sl.services.aw_daemon.stop_background_process",
        lambda *a, **k: stopped.append(True) or True,
    )
    monkeypatch.setattr(aw_autostart, "_spawn_daemon", lambda: True)

    assert aw_autostart.restart_now() is True
    assert stopped


def test_exec_args_prefers_a_real_executable(monkeypatch, tmp_path):
    exe = tmp_path / "system-sl"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    monkeypatch.setattr(autostart_module.sys, "frozen", False, raising=False)
    monkeypatch.setattr(autostart_module.sys, "argv", [str(exe), "--aw-bg"])

    args = autostart_module.CrossPlatformAutostart("SL-ActivityWatch", ["--aw-bg"]).command_args()
    assert args == [str(exe), "--aw-bg"]


def test_exec_args_rejects_a_non_executable_argv0(monkeypatch, tmp_path):
    # ``python -c`` makes argv[0] "-c"; a unit built from that never starts.
    fallback = tmp_path / "system-sl"
    fallback.write_text("#!/bin/sh\n")
    fallback.chmod(0o755)
    monkeypatch.setattr(autostart_module.sys, "frozen", False, raising=False)
    monkeypatch.setattr(autostart_module.sys, "argv", ["-c", "--aw-bg"])
    monkeypatch.setattr(
        autostart_module.shutil,
        "which",
        lambda name: str(fallback) if name == "system-sl" else None,
    )

    args = autostart_module.CrossPlatformAutostart("SL-ActivityWatch", ["--aw-bg"]).command_args()
    assert args == [str(fallback), "--aw-bg"]


def test_exec_args_falls_back_to_the_module(monkeypatch):
    monkeypatch.setattr(autostart_module.sys, "frozen", False, raising=False)
    monkeypatch.setattr(autostart_module.sys, "argv", ["", "--aw-bg"])
    monkeypatch.setattr(autostart_module.shutil, "which", lambda name: None)

    args = autostart_module.CrossPlatformAutostart("SL-ActivityWatch", ["--aw-bg"]).command_args()
    assert args[1:4] == ["-m", "system_sl.frontend.gui.entry", "--aw-bg"]


def test_exec_args_runs_an_existing_py_script_with_the_interpreter(monkeypatch, tmp_path):
    script = tmp_path / "entry.py"
    script.write_text("print('x')\n")
    monkeypatch.setattr(autostart_module.sys, "frozen", False, raising=False)
    monkeypatch.setattr(autostart_module.sys, "argv", [str(script), "--aw-bg"])

    args = autostart_module.CrossPlatformAutostart("SL-ActivityWatch", ["--aw-bg"]).command_args()
    assert args[0] == autostart_module.sys.executable
    assert args[1] == str(script)


class _FakeWinreg:
    HKEY_CURRENT_USER = object()
    KEY_READ = 1
    KEY_SET_VALUE = 2
    REG_SZ = 1

    def __init__(self):
        self.values: dict[str, str] = {}
        self.subkey = None

    def OpenKey(self, root, subkey, reserved=0, access=0):
        self.subkey = subkey
        return (subkey, access)

    def QueryValueEx(self, key, name):
        if name not in self.values:
            raise FileNotFoundError(name)
        return self.values[name], self.REG_SZ

    def SetValueEx(self, key, name, reserved, value_type, value):
        self.values[name] = value

    def DeleteValue(self, key, name):
        if name not in self.values:
            raise FileNotFoundError(name)
        del self.values[name]


@pytest.fixture
def windows_registry(tmp_path, monkeypatch):
    import sys
    import types

    fake = types.ModuleType("winreg")
    for name in ("HKEY_CURRENT_USER", "KEY_READ", "KEY_SET_VALUE", "REG_SZ"):
        setattr(fake, name, getattr(_FakeWinreg, name))
    backend = _FakeWinreg()
    fake.backend = backend
    fake.OpenKey = backend.OpenKey
    fake.QueryValueEx = backend.QueryValueEx
    fake.SetValueEx = backend.SetValueEx
    fake.DeleteValue = backend.DeleteValue
    monkeypatch.setitem(sys.modules, "winreg", fake)
    monkeypatch.setattr(sys, "platform", "win32")
    exe = r"C:\Program Files\THE SYSTEM\system-sl.exe"
    monkeypatch.setattr(aw_autostart, "command_args", lambda: [exe, "--aw-bg"])
    return fake, exe


def test_windows_entry_description():
    assert aw_autostart.windows_entry_description() == (
        "HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run\\SL-ActivityWatch"
    )


def test_windows_sync_writes_registry_run_value(windows_registry):
    fake, exe = windows_registry
    assert aw_autostart.sync(True) == "registry-startup"
    assert fake.backend.subkey == (
        "Software\\Microsoft\\Windows\\CurrentVersion\\Run"
    )
    assert fake.backend.values["SL-ActivityWatch"] == f'"{exe}" --aw-bg'
    assert aw_autostart.is_enabled() is True
    assert aw_autostart.mechanism() == "registry-startup"
    assert aw_autostart._windows_autostart().recorded_args() == [exe, "--aw-bg"]


def test_windows_disable_removes_registry_value(windows_registry):
    fake, _exe = windows_registry
    aw_autostart.sync(True)
    assert aw_autostart.sync(False) == "disabled"
    assert aw_autostart.is_enabled() is False
    assert "SL-ActivityWatch" not in fake.backend.values


def test_windows_repair_paths_updates_moved_executable(windows_registry, monkeypatch):
    fake, _exe = windows_registry
    aw_autostart.sync(True)
    moved = r"D:\Apps\THE SYSTEM\system-sl.exe"
    monkeypatch.setattr(aw_autostart, "command_args", lambda: [moved, "--aw-bg"])
    assert aw_autostart.repair_paths() is True
    assert moved in fake.backend.values["SL-ActivityWatch"]
    assert aw_autostart.repair_paths() is False


def test_windows_start_and_stop_now(windows_registry, monkeypatch):
    import subprocess

    from system_sl.services import aw_daemon

    fake, exe = windows_registry
    launches = []

    class FakeProcess:
        pass

    def fake_popen(args, **kwargs):
        launches.append((args, kwargs))
        return FakeProcess()

    monkeypatch.setattr(aw_autostart.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(aw_autostart.subprocess, "Popen", fake_popen)
    assert aw_autostart.start_now() is True
    assert launches[0][0] == [exe, "--aw-bg"]
    assert launches[0][1]["creationflags"] == 0x08000000
    assert launches[0][1]["stdin"] == subprocess.DEVNULL

    monkeypatch.setattr(aw_daemon, "is_daemon_running", lambda: True)
    assert aw_autostart.is_active() is True

    stopped = []
    monkeypatch.setattr(
        aw_daemon,
        "stop_background_process",
        lambda *a, **k: stopped.append(True) or True,
    )
    assert aw_autostart.stop_now() is True
    assert stopped
    assert aw_autostart.restart_now() is True
    assert len(launches) == 2


def test_windows_cross_platform_entry_round_trips_quoted_path(
    windows_registry, monkeypatch
):
    import sys

    from system_sl.utils.autostart import CrossPlatformAutostart

    fake, exe = windows_registry
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", exe)
    autostart = CrossPlatformAutostart("SL-ActivityWatch", ["--aw-bg"])
    monkeypatch.setattr(autostart, "os_type", "Windows")
    monkeypatch.setattr(autostart, "_get_exec_args", lambda: [exe, "--aw-bg"])
    assert autostart.enable() is True
    assert fake.backend.values["SL-ActivityWatch"] == f'"{exe}" --aw-bg'
    assert autostart.recorded_args() == [exe, "--aw-bg"]
    assert autostart.is_enabled() is True
    assert autostart.disable() is True
    assert autostart.is_enabled() is False
