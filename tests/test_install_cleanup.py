"""Cleanup must restart a running tracker so an updated binary takes effect.

An update replaces the bundled ``aw-server-rust`` (now with the web UI
embedded), but a supervisor that is already running keeps the old process
image. These tests pin the decision of when cleanup restarts it.
"""

import sys
from pathlib import Path

from system_sl.services import aw_binaries, aw_daemon, aw_provider
from system_sl.utils import aw_autostart, install_cleanup


def _wire(monkeypatch, tmp_path, *, running, stale, enabled=True):
    unit = tmp_path / "sl-activitywatch.service"
    unit.write_text("[Unit]\n")

    monkeypatch.setattr(sys, "platform", "linux")
    # Pin the mode: resolve_mode() otherwise reads the developer's real
    # aw_settings.json, which may legitimately be external/off on this machine.
    monkeypatch.setattr(
        aw_provider, "resolve_mode", lambda settings=None: aw_provider.MODE_MANAGED
    )
    monkeypatch.setattr(aw_autostart, "unit_path", lambda: unit)
    monkeypatch.setattr(aw_autostart, "xdg_entry_path", lambda: tmp_path / "missing.desktop")
    monkeypatch.setattr(aw_autostart, "repair_paths", lambda: False)
    monkeypatch.setattr(aw_autostart, "is_active", lambda: running)
    monkeypatch.setattr(aw_daemon, "is_daemon_running", lambda: running)
    monkeypatch.setattr(aw_daemon, "is_aw_user_enabled", lambda: enabled)
    monkeypatch.setattr(
        aw_binaries, "stale_binaries", lambda: ["aw-server-rust"] if stale else []
    )

    calls = []
    monkeypatch.setattr(aw_autostart, "restart_now", lambda: calls.append(True) or True)
    return calls


def test_stale_binary_restarts_a_running_tracker(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path, running=True, stale=True)
    install_cleanup._repair_activitywatch_autostart()
    assert calls


def test_no_restart_when_binaries_are_current(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path, running=True, stale=False)
    install_cleanup._repair_activitywatch_autostart()
    assert not calls


def test_no_restart_when_nothing_is_running(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path, running=False, stale=True)
    install_cleanup._repair_activitywatch_autostart()
    assert not calls


def test_no_restart_when_tracking_is_disabled(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path, running=True, stale=True, enabled=False)
    install_cleanup._repair_activitywatch_autostart()
    assert not calls


def test_unchanged_installed_binaries_do_not_restart_a_running_tracker(
    monkeypatch, tmp_path
):
    """A manifest mismatch with unchanged files must not restart every launch."""
    calls = _wire(monkeypatch, tmp_path, running=True, stale=True)
    monkeypatch.setattr(aw_daemon, "running_binaries_stamp", lambda: "same")
    monkeypatch.setattr(aw_binaries, "installed_stamp", lambda: "same")
    install_cleanup._repair_activitywatch_autostart()
    assert not calls


def test_replaced_installed_binaries_restart_a_running_tracker(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path, running=True, stale=False)
    monkeypatch.setattr(aw_daemon, "running_binaries_stamp", lambda: "old")
    monkeypatch.setattr(aw_binaries, "installed_stamp", lambda: "new")
    install_cleanup._repair_activitywatch_autostart()
    assert calls


def test_windows_stale_component_restarts_tracker(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        aw_provider, "resolve_mode", lambda settings=None: aw_provider.MODE_MANAGED
    )
    monkeypatch.setattr(aw_autostart, "is_enabled", lambda: True)
    monkeypatch.setattr(aw_autostart, "repair_paths", lambda: False)
    monkeypatch.setattr(aw_autostart, "is_active", lambda: False)
    monkeypatch.setattr(aw_daemon, "is_daemon_running", lambda: True)
    monkeypatch.setattr(aw_daemon, "is_aw_user_enabled", lambda: True)
    monkeypatch.setattr(
        aw_binaries, "stale_binaries", lambda: ["aw-watcher-window.exe"]
    )
    calls = []
    monkeypatch.setattr(aw_autostart, "restart_now", lambda: calls.append(True) or True)

    install_cleanup._repair_activitywatch_autostart()
    assert calls


def test_windows_disabled_startup_entry_is_left_alone(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        aw_provider, "resolve_mode", lambda settings=None: aw_provider.MODE_MANAGED
    )
    monkeypatch.setattr(aw_autostart, "is_enabled", lambda: False)
    monkeypatch.setattr(aw_autostart, "repair_paths", lambda: False)
    monkeypatch.setattr(aw_autostart, "is_active", lambda: False)
    monkeypatch.setattr(aw_daemon, "is_daemon_running", lambda: True)
    monkeypatch.setattr(aw_daemon, "is_aw_user_enabled", lambda: True)
    monkeypatch.setattr(aw_binaries, "stale_binaries", lambda: ["aw-server-rust.exe"])
    calls = []
    monkeypatch.setattr(aw_autostart, "restart_now", lambda: calls.append(True) or True)

    install_cleanup._repair_activitywatch_autostart()
    assert not calls


def test_repair_autostart_repoints_changed_command(monkeypatch):
    from system_sl.utils import install_cleanup

    class FakeAutostart:
        def __init__(self):
            self.enabled = True
            self.desired = ["/apps/system-sl-2.0.0-x86_64.AppImage", "--bg"]
            self.recorded = ["/apps/system-sl-1.0.0-x86_64.AppImage", "--bg"]
            self.enable_calls = 0

        def is_enabled(self):
            return self.enabled

        def command_args(self):
            return self.desired

        def recorded_args(self):
            return self.recorded

        def recorded_executable(self):
            return Path(self.recorded[0])

        def enable(self):
            self.enable_calls += 1
            self.recorded = list(self.desired)
            return True

    fake = FakeAutostart()
    monkeypatch.setattr(install_cleanup, "CrossPlatformAutostart", lambda name="SL-Notifier": fake)
    install_cleanup._repair_autostart()
    assert fake.enable_calls == 1


def test_repair_autostart_leaves_current_command_alone(monkeypatch, tmp_path):
    from system_sl.utils import install_cleanup

    executable = tmp_path / "system-sl-2.0.0-x86_64.AppImage"
    executable.write_text("image")

    class FakeAutostart:
        def __init__(self):
            self.enable_calls = 0
            self.args = [str(executable), "--bg"]

        def is_enabled(self):
            return True

        def command_args(self):
            return list(self.args)

        def recorded_args(self):
            return list(self.args)

        def recorded_executable(self):
            return executable

        def enable(self):
            self.enable_calls += 1
            return True

    fake = FakeAutostart()
    monkeypatch.setattr(install_cleanup, "CrossPlatformAutostart", lambda name="SL-Notifier": fake)
    install_cleanup._repair_autostart()
    assert fake.enable_calls == 0
