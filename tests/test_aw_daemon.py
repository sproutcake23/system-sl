"""The per-user ActivityWatch supervisor: singleton, ports and settings."""

import json
import os
from pathlib import Path

import pytest

from system_sl.services import aw_daemon


@pytest.fixture
def daemon(tmp_path, monkeypatch):
    config = tmp_path / "config" / "system-sl"
    monkeypatch.setattr(aw_daemon, "CONFIG_DIR", config)
    monkeypatch.setattr(aw_daemon, "SETTINGS_FILE", config / "aw_settings.json")
    monkeypatch.setattr(aw_daemon, "PID_FILE", config / "aw_daemon.pid")
    monkeypatch.setattr(aw_daemon, "LOCK_FILE", config / "aw_daemon.lock")
    return aw_daemon


def test_enabled_by_default_on_linux(daemon, monkeypatch):
    monkeypatch.setattr(daemon.sys, "platform", "linux")
    assert daemon.is_aw_user_enabled() is True


def test_enabled_by_default_on_windows(daemon, monkeypatch):
    monkeypatch.setattr(daemon.sys, "platform", "win32")
    assert daemon.is_aw_user_enabled() is True


def test_disabled_on_unsupported_platform(daemon, monkeypatch):
    monkeypatch.setattr(daemon.sys, "platform", "darwin")
    assert daemon.is_aw_user_enabled() is False


def test_toggle_persists(daemon, monkeypatch):
    monkeypatch.setattr(daemon.sys, "platform", "linux")
    daemon.set_aw_user_enabled(False)
    assert daemon.is_aw_user_enabled() is False
    daemon.set_aw_user_enabled(True)
    assert daemon.is_aw_user_enabled() is True
    assert json.loads(daemon.SETTINGS_FILE.read_text())["enabled"] is True


def test_break_threshold_defaults_without_writing_settings(daemon):
    assert daemon.configured_break_minutes() == daemon.DEFAULT_BREAK_MINUTES
    assert not daemon.SETTINGS_FILE.exists()


def test_break_threshold_persists_and_clamps(daemon):
    assert daemon.set_break_minutes(15) == 15
    assert daemon.configured_break_minutes() == 15
    assert json.loads(daemon.SETTINGS_FILE.read_text())["break_minutes"] == 15

    assert daemon.set_break_minutes(0) == 1
    assert daemon.set_break_minutes(999) == 120
    assert daemon.configured_break_minutes() == 120


def test_default_port_never_collides_with_upstream(daemon, monkeypatch):
    monkeypatch.setattr(daemon.os, "getuid", lambda: 0, raising=False)
    port = daemon.default_port()
    assert daemon.PORT_RANGE_START <= port <= daemon.PORT_RANGE_END
    assert port != 5600


def test_allocate_port_skips_5600_and_busy_ports(daemon, monkeypatch):
    monkeypatch.setattr(daemon, "default_port", lambda: 5601)
    monkeypatch.setattr(daemon, "is_aw_server_alive", lambda port=None: False)
    monkeypatch.setattr(daemon, "_port_free", lambda port: port == 5605)

    assert daemon.allocate_port(5600) == 5605


def test_runtime_config_persists_port_and_database(daemon, monkeypatch, tmp_path):
    database = tmp_path / "data" / "sqlite.db"
    monkeypatch.setattr(daemon, "allocate_port", lambda preferred=None: 5612)
    monkeypatch.setattr(daemon.aw_binaries, "database_path", lambda: database)

    config = daemon.runtime_config()
    assert config["port"] == 5612
    assert config["db_path"] == str(database)
    assert config["idle_timeout"] == daemon.DEFAULT_IDLE_TIMEOUT
    assert database.parent.is_dir()
    assert json.loads(daemon.SETTINGS_FILE.read_text())["port"] == 5612


def test_pid_identity_checks_the_command_line(daemon, monkeypatch):
    monkeypatch.setattr(daemon.os, "kill", lambda pid, sig: None)
    monkeypatch.setattr(
        daemon, "_read_cmdline", lambda pid: ["/opt/system-sl", "--aw-bg"]
    )
    assert daemon._pid_is_our_daemon(4242) is True

    monkeypatch.setattr(daemon, "_read_cmdline", lambda pid: ["/usr/bin/firefox"])
    assert daemon._pid_is_our_daemon(4242) is False


def test_stale_pid_file_is_removed(daemon, monkeypatch):
    daemon.CONFIG_DIR.mkdir(parents=True)
    daemon.PID_FILE.write_text("999999")
    monkeypatch.setattr(daemon, "_pid_is_our_daemon", lambda pid: False)

    assert daemon.is_daemon_running() is False
    assert not daemon.PID_FILE.exists()


def test_running_pid_file_is_kept(daemon, monkeypatch):
    daemon.CONFIG_DIR.mkdir(parents=True)
    daemon.PID_FILE.write_text(str(os.getpid()))
    monkeypatch.setattr(daemon, "_pid_is_our_daemon", lambda pid: True)

    assert daemon.is_daemon_running() is True
    assert daemon.PID_FILE.exists()


def test_invalid_pid_file_is_removed(daemon):
    daemon.CONFIG_DIR.mkdir(parents=True)
    daemon.PID_FILE.write_text("not a pid")
    assert daemon.is_daemon_running() is False
    assert not daemon.PID_FILE.exists()


def test_running_binaries_stamp_round_trips(daemon, monkeypatch):
    monkeypatch.setattr(daemon.aw_binaries, "installed_stamp", lambda: "stamp-1")
    daemon.CONFIG_DIR.mkdir(parents=True)
    daemon.write_running_binaries_stamp()
    assert daemon.running_binaries_stamp() == "stamp-1"


def _wire_enable(daemon, monkeypatch, *, recorded, installed, stale=()):
    monkeypatch.setattr(daemon, "set_aw_user_enabled", lambda _v: None)
    monkeypatch.setattr(daemon.aw_autostart, "sync", lambda _enabled: "systemd-user")
    monkeypatch.setattr(daemon, "ensure_gnome_wayland_extension", lambda: "active")
    monkeypatch.setattr(daemon, "is_daemon_running", lambda: True)
    monkeypatch.setattr(daemon, "running_binaries_stamp", lambda: recorded)
    monkeypatch.setattr(daemon.aw_binaries, "installed_stamp", lambda: installed)
    monkeypatch.setattr(daemon.aw_binaries, "stale_binaries", lambda: list(stale))
    restarted = []
    monkeypatch.setattr(
        daemon.aw_autostart, "restart_now", lambda: restarted.append(True) or True
    )
    return restarted


def test_enable_restarts_a_supervisor_running_old_binaries(daemon, monkeypatch):
    restarted = _wire_enable(daemon, monkeypatch, recorded="old", installed="new")
    daemon.enable_activitywatch()
    assert restarted


def test_enable_keeps_supervisor_running_current_binaries(daemon, monkeypatch):
    restarted = _wire_enable(
        daemon, monkeypatch, recorded="same", installed="same", stale=("x",)
    )
    daemon.enable_activitywatch()
    assert not restarted


def test_enable_ignores_stale_list_without_a_replacement_source(daemon, monkeypatch):
    restarted = _wire_enable(daemon, monkeypatch, recorded=None, installed="new")
    daemon.enable_activitywatch()
    assert not restarted


def test_instance_lock_is_exclusive(daemon):
    assert daemon._acquire_instance_lock() is not None
    try:
        # flock conflicts across open file descriptions, including a second
        # open in the same process, so this is a real singleton check.
        assert daemon._acquire_instance_lock() is None
        assert daemon.LOCK_FILE.is_file()
    finally:
        daemon._release_instance_lock()
    assert daemon._lock_handle is None


def test_activitywatch_status_reports_the_session(daemon, monkeypatch):
    monkeypatch.setattr(
        daemon.aw_env, "detect_session", lambda: daemon.aw_env.SessionInfo()
    )
    monkeypatch.setattr(
        daemon.aw_env,
        "support_status",
        lambda: daemon.aw_env.SupportStatus(
            supported=True,
            reason="",
            arch="x86_64",
            libc="glibc 2.44",
            systemd=True,
        ),
    )
    monkeypatch.setattr(daemon, "is_daemon_running", lambda: True)
    monkeypatch.setattr(daemon, "is_aw_server_alive", lambda port=None: False)
    monkeypatch.setattr(daemon, "upstream_activitywatch_running", lambda: False)
    monkeypatch.setattr(daemon.aw_autostart, "mechanism", lambda session=None: "systemd-user")

    status = daemon.activitywatch_status()
    assert status["supported"] is True
    assert status["daemon_running"] is True
    assert status["autostart"] == "systemd-user"


def test_gnome_extension_is_installed_and_patched(daemon, tmp_path, monkeypatch):
    session = daemon.aw_env.SessionInfo(
        session_type="wayland", desktop="gnome", compositor="gnome"
    )
    source = tmp_path / "source"
    source.mkdir()
    (source / "metadata.json").write_text(
        json.dumps({"uuid": "focused-window-dbus@flexagoon.com",
                    "shell-version": ["50"]})
    )
    (source / "extension.js").write_text("// extension")

    monkeypatch.setattr(daemon.aw_env, "detect_session", lambda: session)
    monkeypatch.setattr(daemon, "_extension_source_dir", lambda: source)
    monkeypatch.setattr(daemon, "_extension_destination", lambda: tmp_path / "dest")
    monkeypatch.setattr(daemon, "_gnome_major_version", lambda: 99)
    monkeypatch.setattr(daemon, "_gnome_dbus_ready", lambda: False)
    monkeypatch.setattr(daemon.shutil, "which", lambda name: None)

    assert daemon.ensure_gnome_wayland_extension() == "needs_relogin"
    destination = tmp_path / "dest"
    metadata = json.loads((destination / "metadata.json").read_text())
    assert "99" in metadata["shell-version"]
    assert metadata["_system_sl_patched"] is True
    assert (destination / "extension.js").read_text() == "// extension"


def test_gnome_extension_is_not_installed_elsewhere(daemon, monkeypatch):
    monkeypatch.setattr(
        daemon.aw_env,
        "detect_session",
        lambda: daemon.aw_env.SessionInfo(
            session_type="wayland", desktop="sway", compositor="sway"
        ),
    )
    assert daemon.ensure_gnome_wayland_extension() == "not_needed"


def test_external_server_is_not_started_or_restarted(daemon, monkeypatch):
    child = daemon._Child("aw-server-rust", ["/bin/false"], {})
    child.external = True
    started: list[bool] = []
    monkeypatch.setattr(child, "start", lambda: started.append(True))

    child.supervise(100.0)
    assert started == []


def test_windows_default_config_dir_uses_appdata(tmp_path, monkeypatch):
    monkeypatch.setattr(aw_daemon.sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    assert aw_daemon.default_config_dir() == tmp_path / "roaming" / "system-sl"


def test_windows_default_port_uses_username_not_uid(daemon, monkeypatch):
    monkeypatch.setattr(daemon.sys, "platform", "win32")
    monkeypatch.setenv("USERNAME", "alice")
    monkeypatch.setattr(
        daemon.os, "getuid", lambda: (_ for _ in ()).throw(AssertionError("getuid")),
        raising=False,
    )
    port = daemon.default_port()
    assert daemon.PORT_RANGE_START <= port <= daemon.PORT_RANGE_END
    assert port != 5600
    assert daemon.default_port() == port


def test_windows_pid_identity_checks_process_image(daemon, monkeypatch):
    monkeypatch.setattr(daemon.sys, "platform", "win32")
    monkeypatch.setattr(
        daemon.os,
        "kill",
        lambda *args: (_ for _ in ()).throw(AssertionError("os.kill on Windows")),
    )
    images = {
        10: r"C:\Users\me\AppData\Local\system-sl\system-sl.exe",
        11: r"C:\Python\python.exe",
        12: r"C:\Windows\System32\notepad.exe",
    }
    monkeypatch.setattr(daemon, "_windows_process_image", lambda pid: images.get(pid))
    assert daemon._pid_is_our_daemon(10) is True
    assert daemon._pid_is_our_daemon(11) is True
    assert daemon._pid_is_our_daemon(12) is False
    assert daemon._pid_is_our_daemon(99) is False


def test_windows_stop_background_process_kills_child_tree(daemon, monkeypatch):
    daemon.CONFIG_DIR.mkdir(parents=True)
    daemon.PID_FILE.write_text("4321")
    monkeypatch.setattr(daemon.sys, "platform", "win32")
    monkeypatch.setattr(daemon, "_pid_is_our_daemon", lambda pid: pid == 4321)
    calls = []

    def fake_terminate(pid, timeout=5.0, *, tree=False):
        calls.append((pid, timeout, tree))
        return True

    monkeypatch.setattr(daemon, "_windows_terminate_process", fake_terminate)
    assert daemon.stop_background_process(timeout=2.0) is True
    assert calls == [(4321, 2.0, True)]
    assert not daemon.PID_FILE.exists()


def test_windows_settings_lock_uses_msvcrt(daemon, monkeypatch):
    monkeypatch.setattr(daemon.sys, "platform", "win32")
    calls = []

    class FakeMsvcrt:
        LK_LOCK = 3
        LK_UNLCK = 4

        @staticmethod
        def locking(fd, mode, size):
            calls.append((mode, size))

    import sys as _sys

    monkeypatch.setitem(_sys.modules, "msvcrt", FakeMsvcrt)
    with daemon._settings_file_lock():
        pass
    assert calls == [(FakeMsvcrt.LK_LOCK, 1), (FakeMsvcrt.LK_UNLCK, 1)]


def test_windows_instance_lock_uses_msvcrt(daemon, monkeypatch):
    monkeypatch.setattr(daemon.sys, "platform", "win32")
    state = {"locked": False}
    calls = []

    class FakeMsvcrt:
        LK_NBLCK = 1
        LK_UNLCK = 2

        @staticmethod
        def locking(fd, mode, size):
            if mode == FakeMsvcrt.LK_NBLCK:
                if state["locked"]:
                    raise OSError("locked")
                state["locked"] = True
            else:
                state["locked"] = False
            calls.append((mode, size))

    import sys as _sys

    monkeypatch.setitem(_sys.modules, "msvcrt", FakeMsvcrt)
    first = daemon._acquire_instance_lock()
    assert first is not None
    try:
        assert daemon._acquire_instance_lock() is None
    finally:
        daemon._release_instance_lock()
    assert state["locked"] is False
    assert calls[0] == (FakeMsvcrt.LK_NBLCK, 1)
    assert calls[-1] == (FakeMsvcrt.LK_UNLCK, 1)
    assert daemon._lock_handle is None


def test_windows_daemon_starts_server_and_two_watchers(daemon, monkeypatch, tmp_path):
    state = {"enabled": True}
    db = tmp_path / "activity" / "sqlite.db"
    binaries = {
        "aw-server-rust.exe": Path("/aw/aw-server-rust/aw-server-rust.exe"),
        "aw-watcher-window.exe": Path("/aw/aw-watcher-window/aw-watcher-window.exe"),
        "aw-watcher-afk.exe": Path("/aw/aw-watcher-afk/aw-watcher-afk.exe"),
    }

    class FakeChild:
        instances: list = []

        def __init__(self, name, args, env):
            self.name = name
            self.args = args
            self.env = env
            self.process = None
            self.external = False
            self.started = False
            self.stopped = False
            FakeChild.instances.append(self)

        def start(self):
            self.started = True
            if self.name == "aw-server-rust":
                state["server_alive"] = True

        def stop(self, timeout=5.0):
            self.stopped = True

        def supervise(self, now):
            pass

    monkeypatch.setattr(daemon.sys, "platform", "win32")
    monkeypatch.setattr(daemon, "is_aw_user_enabled", lambda: state["enabled"])
    monkeypatch.setattr(daemon, "_acquire_instance_lock", lambda: object())
    monkeypatch.setattr(daemon, "_release_instance_lock", lambda: state.update(released=True))
    monkeypatch.setattr(daemon, "harden_permissions", lambda: None)
    monkeypatch.setattr(
        daemon.aw_env,
        "support_status",
        lambda: daemon.aw_env.SupportStatus(True, "", "x86_64", "Windows", False),
    )
    session = daemon.aw_env.SessionInfo(
        session_type="windows", desktop="windows", compositor="windows"
    )
    monkeypatch.setattr(daemon.aw_env, "wait_for_session", lambda timeout=180: session)
    monkeypatch.setattr(daemon.aw_env, "session_environment", lambda session=None: {})
    monkeypatch.setattr(
        daemon.aw_env, "prepare_watcher_runtime_dirs", lambda: None
    )
    monkeypatch.setattr(
        daemon,
        "runtime_config",
        lambda: {"port": 5611, "db_path": str(db), "idle_timeout": 180},
    )
    monkeypatch.setattr(daemon, "ensure_gnome_wayland_extension", lambda: "not_needed")
    monkeypatch.setattr(daemon.aw_binaries, "ensure_binaries", lambda **kwargs: binaries)
    monkeypatch.setattr(daemon, "upstream_activitywatch_running", lambda: False)
    monkeypatch.setattr(
        daemon, "is_aw_server_alive", lambda port=None: state.get("server_alive", False)
    )
    monkeypatch.setattr(daemon, "_Child", FakeChild)
    monkeypatch.setattr(daemon.signal, "signal", lambda *args: None)

    def fake_sleep(_seconds):
        state["enabled"] = False

    monkeypatch.setattr(daemon.time, "sleep", fake_sleep)

    assert daemon.run_activitywatch_daemon() == 0
    assert [child.name for child in FakeChild.instances] == [
        "aw-server-rust",
        "aw-watcher-window",
        "aw-watcher-afk",
    ]
    server, window, afk = FakeChild.instances
    assert all(child.started and child.stopped for child in FakeChild.instances)
    assert "--dbpath" in server.args and str(db) in server.args
    assert "--timeout" not in window.args
    assert afk.args[afk.args.index("--timeout") + 1] == "180"
    assert window.args[-4:] == ["--host", "127.0.0.1", "--port", "5611"]
    assert state.get("released") is True
    assert not daemon.PID_FILE.exists()


def test_windows_terminate_process_uses_taskkill_tree(monkeypatch):
    import subprocess

    calls = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(
        aw_daemon.shutil,
        "which",
        lambda name: "/usr/bin/taskkill" if name == "taskkill" else None,
    )
    monkeypatch.setattr(aw_daemon.subprocess, "run", fake_run)
    assert aw_daemon._windows_terminate_process(4242, tree=True) is True
    assert calls[0][0] == ["/usr/bin/taskkill", "/PID", "4242", "/T", "/F"]
