"""The per-user ActivityWatch supervisor: singleton, ports and settings."""

import json
import os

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


def test_disabled_on_windows(daemon, monkeypatch):
    monkeypatch.setattr(daemon.sys, "platform", "win32")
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
