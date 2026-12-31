"""Session detection and compositor integration for ActivityWatch."""

import subprocess
from pathlib import Path

import pytest

from system_sl.services import aw_env


@pytest.fixture
def session_for(tmp_path):
    def build(**values):
        defaults = dict(
            session_type="wayland",
            desktop="sway:wlroots",
            compositor="sway",
            wayland_display="wayland-9",
            runtime_dir=str(tmp_path),
        )
        defaults.update(values)
        return aw_env.SessionInfo(**defaults)

    return build


def test_arch_aliases(monkeypatch):
    monkeypatch.setattr(aw_env.platform, "machine", lambda: "aarch64")
    assert aw_env.arch_key() == "aarch64"
    monkeypatch.setattr(aw_env.platform, "machine", lambda: "AMD64")
    assert aw_env.arch_key() == "x86_64"
    monkeypatch.setattr(aw_env.platform, "machine", lambda: "riscv64")
    assert aw_env.arch_key() is None


def test_session_environment_carries_compositor_sockets(session_for):
    session = session_for(
        sway_socket="/run/user/1000/sway-ipc.1000.1.sock",
        hyprland_signature="sig",
        dbus_address="unix:path=/run/user/1000/bus",
    )
    env = aw_env.session_environment(session)
    assert env["WAYLAND_DISPLAY"] == "wayland-9"
    assert env["SWAYSOCK"] == "/run/user/1000/sway-ipc.1000.1.sock"
    assert env["HYPRLAND_INSTANCE_SIGNATURE"] == "sig"
    assert env["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/run/user/1000/bus"


def test_detect_session_uses_the_environment(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "wayland-7").touch()
    (runtime / "bus").touch()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-7")
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "Hyprland")
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    monkeypatch.setattr(aw_env, "_compositor_from_processes", lambda: ("", {}))
    monkeypatch.setattr(aw_env, "_loginctl_session", lambda: {})

    session = aw_env.detect_session()
    assert session.is_wayland
    assert session.wayland_display == "wayland-7"
    assert session.runtime_dir == str(runtime)
    assert session.dbus_address == f"unix:path={runtime / 'bus'}"


def test_support_status_accepts_windows_x86_64(monkeypatch):
    monkeypatch.setattr(aw_env.sys, "platform", "win32")
    monkeypatch.setattr(aw_env.platform, "machine", lambda: "AMD64")
    status = aw_env.support_status()
    assert status.supported is True
    assert status.arch == "x86_64"
    assert status.libc == "Windows"
    assert status.systemd is False
    assert status.session.is_windows
    assert status.session.has_graphics


def test_support_status_rejects_other_windows_architectures(monkeypatch):
    monkeypatch.setattr(aw_env.sys, "platform", "win32")
    monkeypatch.setattr(aw_env.platform, "machine", lambda: "ARM64")
    status = aw_env.support_status()
    assert not status.supported
    assert "x86_64 only" in status.reason


def test_support_status_rejects_other_platforms(monkeypatch):
    monkeypatch.setattr(aw_env.sys, "platform", "darwin")
    status = aw_env.support_status()
    assert not status.supported
    assert "Linux and Windows" in status.reason


def test_windows_session_and_autostart_are_platform_driven(monkeypatch):
    monkeypatch.setattr(aw_env.sys, "platform", "win32")
    session = aw_env.detect_session()
    assert session.is_windows and session.has_graphics
    assert aw_env.session_environment(session) == {}
    assert aw_env.autostart_mechanism(session) == "registry-startup"
    assert aw_env.wait_for_session(timeout=0).is_windows


def test_support_status_requires_a_graphical_session(monkeypatch):
    monkeypatch.setattr(aw_env.sys, "platform", "linux")
    monkeypatch.setattr(aw_env, "detect_session", lambda: aw_env.SessionInfo())
    monkeypatch.setattr(aw_env, "arch_key", lambda: "x86_64")
    monkeypatch.setattr(aw_env, "systemd_user_available", lambda: True)
    status = aw_env.support_status()
    assert not status.supported
    assert "graphical" in status.reason


def test_nudge_sway_refocuses_the_focused_node(monkeypatch, session_for):
    calls: list[list[str]] = []

    def fake_run(args, **kwargs):
        calls.append(list(args))
        if args[1:] == ["-t", "get_tree"]:
            return subprocess.CompletedProcess(
                args,
                0,
                stdout='{"focused": false, "nodes": [{"id": 42, "type": "con", '
                '"focused": true, "nodes": []}]}',
                stderr="",
            )
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(aw_env.shutil, "which", lambda name: "/usr/bin/swaymsg")
    monkeypatch.setattr(aw_env.subprocess, "run", fake_run)

    assert aw_env.nudge_focused_window(session_for()) is True
    assert calls[1] == ["/usr/bin/swaymsg", "[con_id=42]", "focus"]


def test_nudge_sway_focuses_a_window_when_the_workspace_has_focus(
    monkeypatch, session_for
):
    calls: list[list[str]] = []
    tree = (
        '{"focused": false, "nodes": [{"id": 3, "type": "workspace", '
        '"focused": true, "nodes": [{"id": 7, "type": "con", "focused": false, '
        '"nodes": []}]}]}'
    )

    def fake_run(args, **kwargs):
        calls.append(list(args))
        if args[1:] == ["-t", "get_tree"]:
            return subprocess.CompletedProcess(args, 0, stdout=tree, stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(aw_env.shutil, "which", lambda name: "/usr/bin/swaymsg")
    monkeypatch.setattr(aw_env.subprocess, "run", fake_run)

    assert aw_env.nudge_focused_window(session_for()) is True
    assert calls[-1] == ["/usr/bin/swaymsg", "[con_id=7]", "focus"]


def test_nudge_sway_force_cycles_through_another_window(monkeypatch, session_for):
    calls: list[list[str]] = []
    tree = (
        '{"nodes": [{"id": 42, "type": "con", "focused": true, "nodes": []}, '
        '{"id": 43, "type": "con", "focused": false, "nodes": []}]}'
    )

    def fake_run(args, **kwargs):
        calls.append(list(args))
        if args[1:] == ["-t", "get_tree"]:
            return subprocess.CompletedProcess(args, 0, stdout=tree, stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(aw_env.shutil, "which", lambda name: "/usr/bin/swaymsg")
    monkeypatch.setattr(aw_env.subprocess, "run", fake_run)

    assert aw_env.nudge_focused_window(session_for(), force=True) is True
    focus_calls = [call for call in calls if call[1].startswith("[con_id=")]
    assert focus_calls == [
        ["/usr/bin/swaymsg", "[con_id=43]", "focus"],
        ["/usr/bin/swaymsg", "[con_id=42]", "focus"],
    ]


def test_nudge_hyprland_refocuses_the_active_address(monkeypatch, session_for):
    calls: list[list[str]] = []

    def fake_run(args, **kwargs):
        calls.append(list(args))
        if args[1:] == ["-j", "activewindow"]:
            return subprocess.CompletedProcess(
                args, 0, stdout='{"address": "0xabc"}', stderr=""
            )
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(aw_env.shutil, "which", lambda name: "/usr/bin/hyprctl")
    monkeypatch.setattr(aw_env.subprocess, "run", fake_run)

    assert aw_env.nudge_focused_window(session_for(compositor="hyprland")) is True
    assert calls[-1] == [
        "/usr/bin/hyprctl",
        "dispatch",
        "focuswindow",
        "address:0xabc",
    ]


def test_nudge_hyprland_falls_back_to_the_first_client(monkeypatch, session_for):
    calls: list[list[str]] = []

    def fake_run(args, **kwargs):
        calls.append(list(args))
        if args[1:] == ["-j", "activewindow"]:
            return subprocess.CompletedProcess(args, 0, stdout="{}", stderr="")
        if args[1:] == ["-j", "clients"]:
            return subprocess.CompletedProcess(
                args,
                0,
                stdout='[{"address": "0x1", "mapped": true}, {"address": "0x2"}]',
                stderr="",
            )
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(aw_env.shutil, "which", lambda name: "/usr/bin/hyprctl")
    monkeypatch.setattr(aw_env.subprocess, "run", fake_run)

    assert aw_env.nudge_focused_window(session_for(compositor="hyprland")) is True
    assert calls[-1] == [
        "/usr/bin/hyprctl",
        "dispatch",
        "focuswindow",
        "address:0x1",
    ]


def test_nudge_hyprland_force_cycles_through_another_client(monkeypatch, session_for):
    calls: list[list[str]] = []

    def fake_run(args, **kwargs):
        calls.append(list(args))
        if args[1:] == ["-j", "activewindow"]:
            return subprocess.CompletedProcess(
                args, 0, stdout='{"address": "0x2"}', stderr=""
            )
        if args[1:] == ["-j", "clients"]:
            return subprocess.CompletedProcess(
                args,
                0,
                stdout='[{"address": "0x1", "mapped": true}, {"address": "0x2"}]',
                stderr="",
            )
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(aw_env.shutil, "which", lambda name: "/usr/bin/hyprctl")
    monkeypatch.setattr(aw_env.subprocess, "run", fake_run)

    assert aw_env.nudge_focused_window(session_for(compositor="hyprland"), force=True)
    dispatches = [call for call in calls if "dispatch" in call]
    assert dispatches == [
        ["/usr/bin/hyprctl", "dispatch", "focuswindow", "address:0x1"],
        ["/usr/bin/hyprctl", "dispatch", "focuswindow", "address:0x2"],
    ]


def test_nudge_is_a_noop_on_other_compositors(session_for):
    assert aw_env.nudge_focused_window(session_for(compositor="gnome")) is False


def test_nudge_kde_loads_and_runs_a_kwin_script(monkeypatch, session_for):
    calls = []

    monkeypatch.setattr(aw_env, "_kwin_dbus_tool", lambda: ("qdbus6", "qdbus"))

    def fake_method(tool_style, object_path, interface, method, args=()):
        calls.append((object_path, interface, method))
        return "42" if method == "loadScript" else ""

    monkeypatch.setattr(aw_env, "_kwin_method", fake_method)

    assert aw_env.nudge_focused_window(session_for(compositor="kde")) is True
    methods = [call[2] for call in calls]
    assert "loadScript" in methods
    assert "run" in methods
    assert "unloadScript" in methods
    # The script number is needed to run only our script, not the watcher's.
    assert any(path == "/Scripting/Script42" for path, _, _ in calls)


def test_nudge_kde_without_a_dbus_tool_is_a_noop(monkeypatch, session_for):
    monkeypatch.setattr(aw_env, "_kwin_dbus_tool", lambda: None)
    assert aw_env.nudge_focused_window(session_for(compositor="kde")) is False


def test_nudge_kde_returns_false_when_the_script_cannot_load(monkeypatch, session_for):
    monkeypatch.setattr(aw_env, "_kwin_dbus_tool", lambda: ("qdbus6", "qdbus"))
    monkeypatch.setattr(aw_env, "_kwin_method", lambda *a, **k: None)
    assert aw_env.nudge_focused_window(session_for(compositor="kde")) is False


def test_manual_autostart_hint_uses_compositor_syntax(monkeypatch, session_for):
    from system_sl.utils.autostart import CrossPlatformAutostart

    monkeypatch.setattr(
        CrossPlatformAutostart, "command_args", lambda self: ["/opt/app", "--aw-bg"]
    )
    monkeypatch.setattr(
        aw_env, "detect_session", lambda: session_for(compositor="hyprland")
    )
    assert aw_env.manual_autostart_hint() == "exec-once = /opt/app --aw-bg"

    monkeypatch.setattr(aw_env, "detect_session", lambda: session_for())
    assert aw_env.manual_autostart_hint() == "exec /opt/app --aw-bg"


def test_libc_description_is_never_empty():
    assert aw_env.libc_description()


def test_wait_for_session_returns_immediately_without_graphics(monkeypatch):
    monkeypatch.setattr(aw_env, "detect_session", lambda: aw_env.SessionInfo())
    monkeypatch.setattr(aw_env.time, "sleep", lambda _seconds: None)
    session = aw_env.wait_for_session(timeout=0)
    assert not session.has_graphics


def test_extension_script_is_bundled():
    # The repository checkout is one of the places the daemon looks for the
    # GNOME extension, so a source run must never silently miss it.
    extension = (
        Path(aw_env.__file__).resolve().parents[3]
        / "packaging"
        / "activitywatch"
        / "gnome-shell-extensions"
        / "focused-window-dbus@flexagoon.com"
    )
    assert (extension / "metadata.json").is_file()
    assert (extension / "extension.js").is_file()


def test_prepare_watcher_runtime_dirs_creates_shared_queue_dir(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(aw_env.sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    aw_env.prepare_watcher_runtime_dirs()
    queue = tmp_path / "activitywatch" / "activitywatch" / "aw-client" / "queued"
    assert queue.is_dir()


def test_prepare_watcher_runtime_dirs_noop_off_windows(tmp_path, monkeypatch):
    monkeypatch.setattr(aw_env.sys, "platform", "linux")
    monkeypatch.setattr(aw_env.os, "name", "posix", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    aw_env.prepare_watcher_runtime_dirs()
    assert not (tmp_path / "activitywatch").exists()
