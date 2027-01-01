"""Stale app process discovery and cleanup after updates."""

import time
from pathlib import Path

from system_sl.utils import process_cleanup as pc


def _appimage(tmp_path: str, name: str) -> Path:
    path = Path(tmp_path) / name
    path.write_text("image")
    return path


def test_current_process_role_reads_flags():
    assert pc.current_process_role([]) == "gui"
    assert pc.current_process_role(["--bg"]) == "notifier"
    assert pc.current_process_role(["foo", "--aw-bg"]) == "aw"


def test_role_from_full_cmdline():
    assert pc._role_from_args(["system-sl", "--bg"]) == "notifier"
    assert pc._role_from_args(["system-sl", "--aw-bg"]) == "aw"
    assert pc._role_from_args(["system-sl"]) == "gui"


def test_is_stale_process_different_path(tmp_path):
    current = _appimage(tmp_path, "system-sl-2.0.0-x86_64.AppImage")
    old = _appimage(tmp_path, "system-sl-1.0.0-x86_64.AppImage")
    proc = pc.AppProcess(
        pid=99999,
        role="notifier",
        app_path=str(old),
        start_time=time.time(),
    )
    assert pc.is_stale_process(proc, current, current.stat().st_mtime) is True


def test_is_stale_process_old_instance_same_path(tmp_path):
    current = _appimage(tmp_path, "system-sl-2.0.0-x86_64.AppImage")
    mtime = current.stat().st_mtime
    old = pc.AppProcess(
        pid=99999,
        role="notifier",
        app_path=str(current),
        start_time=mtime - 10,
    )
    fresh = pc.AppProcess(
        pid=99998,
        role="notifier",
        app_path=str(current),
        start_time=mtime + 10,
    )
    assert pc.is_stale_process(old, current, mtime) is True
    assert pc.is_stale_process(fresh, current, mtime) is False


def test_is_stale_never_current_or_ancestor(tmp_path):
    current = _appimage(tmp_path, "system-sl-2.0.0-x86_64.AppImage")
    old = _appimage(tmp_path, "system-sl-1.0.0-x86_64.AppImage")
    self_proc = pc.AppProcess(
        pid=pc.os.getpid(), role="gui", app_path=str(old), start_time=0
    )
    ancestor = pc.AppProcess(
        pid=99999, role="gui", app_path=str(old), start_time=0, is_ancestor=True
    )
    assert pc.is_stale_process(self_proc, current, current.stat().st_mtime) is False
    assert pc.is_stale_process(ancestor, current, current.stat().st_mtime) is False


def test_reap_stops_stale_and_restarts_roles(monkeypatch, tmp_path):
    current = _appimage(tmp_path, "system-sl-2.0.0-x86_64.AppImage")
    old = _appimage(tmp_path, "system-sl-1.0.0-x86_64.AppImage")
    mtime = current.stat().st_mtime
    procs = [
        pc.AppProcess(pid=101, role="notifier", app_path=str(old), start_time=0),
        pc.AppProcess(pid=102, role="aw", app_path=str(old), start_time=0),
        pc.AppProcess(pid=103, role="gui", app_path=str(current), start_time=mtime + 10),
    ]
    killed = []
    restarted = []
    monkeypatch.setattr(pc, "current_app_path", lambda: current)
    monkeypatch.setattr(pc, "scan_app_processes", lambda path: procs)
    monkeypatch.setattr(
        pc, "terminate_process", lambda proc, timeout=3.0: killed.append(proc.pid) or True
    )
    monkeypatch.setattr(
        pc,
        "restart_background_services",
        lambda roles, **kwargs: restarted.append((roles, kwargs)),
    )

    roles = pc.reap_app_processes()

    assert killed == [101, 102]
    assert roles == {"notifier", "aw"}
    assert restarted
    assert restarted[0][0] == {"notifier", "aw"}
    assert "gui" in restarted[0][1]["live_roles"]


def test_reap_include_all_other_during_update(monkeypatch, tmp_path):
    current = _appimage(tmp_path, "system-sl-2.0.0-x86_64.AppImage")
    procs = [
        pc.AppProcess(pid=201, role="gui", app_path=str(current), start_time=time.time() + 50),
        pc.AppProcess(pid=202, role="notifier", app_path=str(current), start_time=time.time() + 50),
    ]
    killed = []
    monkeypatch.setattr(pc, "current_app_path", lambda: current)
    monkeypatch.setattr(pc, "scan_app_processes", lambda path: procs)
    monkeypatch.setattr(
        pc, "terminate_process", lambda proc, timeout=3.0: killed.append(proc.pid) or True
    )
    monkeypatch.setattr(pc, "restart_background_services", lambda *a, **k: None)

    roles = pc.reap_app_processes(include_all_other=True)

    assert killed == [201, 202]
    assert roles == {"gui", "notifier"}


def test_reap_noop_for_source_checkout(monkeypatch):
    monkeypatch.setattr(pc, "current_app_path", lambda: None)
    assert pc.reap_app_processes() == set()


def test_restart_background_services_spawns_expected(monkeypatch):
    spawned = []
    monkeypatch.setattr(pc, "_spawn_role", lambda role: spawned.append(role) or True)
    monkeypatch.setattr(pc, "_should_restart_notifier", lambda: True)
    monkeypatch.setattr(pc, "_should_restart_aw", lambda **_kwargs: True)

    import system_sl.utils.aw_autostart as aw_autostart

    restarted = []
    monkeypatch.setattr(aw_autostart, "restart_now", lambda: restarted.append(True) or False)

    pc.restart_background_services(
        {"notifier", "aw", "gui"},
        live_roles=set(),
        allow_gui=True,
    )
    # restart_now failed, so the fallback spawn starts the AW daemon too.
    assert spawned == ["notifier", "aw", "gui"]
    assert restarted


def test_restart_background_services_respects_disabled_and_live(monkeypatch):
    spawned = []
    restart_calls = []
    monkeypatch.setattr(pc, "_spawn_role", lambda role: spawned.append(role) or True)
    monkeypatch.setattr(pc, "_should_restart_notifier", lambda: False)

    import system_sl.services.aw_provider as aw_provider
    import system_sl.services.aw_daemon as aw_daemon
    import system_sl.utils.aw_autostart as aw_autostart

    monkeypatch.setattr(aw_daemon, "is_aw_user_enabled", lambda: False)
    monkeypatch.setattr(
        aw_provider, "resolve_mode", lambda settings=None: aw_provider.MODE_MANAGED
    )
    monkeypatch.setattr(
        aw_autostart, "restart_now", lambda: restart_calls.append(True) or True
    )

    pc.restart_background_services(
        {"notifier", "aw", "gui"},
        live_roles={"aw"},
        allow_gui=False,
    )
    assert spawned == []
    assert restart_calls == []


def test_restart_aw_survives_disabled_autostart_when_it_was_running(monkeypatch):
    spawned = []
    restart_calls = []
    monkeypatch.setattr(pc, "_spawn_role", lambda role: spawned.append(role) or True)
    monkeypatch.setattr(pc, "_should_restart_notifier", lambda: False)

    import system_sl.services.aw_provider as aw_provider
    import system_sl.services.aw_daemon as aw_daemon
    import system_sl.utils.aw_autostart as aw_autostart

    monkeypatch.setattr(aw_daemon, "is_aw_user_enabled", lambda: False)
    monkeypatch.setattr(
        aw_provider, "resolve_mode", lambda settings=None: aw_provider.MODE_MANAGED
    )
    monkeypatch.setattr(
        aw_autostart, "restart_now", lambda: restart_calls.append(True) or True
    )

    pc.restart_background_services({"aw"}, live_roles=set(), allow_gui=False)
    assert restart_calls == [True]
    assert spawned == []


def test_restart_aw_not_attempted_when_mode_external(monkeypatch):
    spawned = []
    restart_calls = []
    monkeypatch.setattr(pc, "_spawn_role", lambda role: spawned.append(role) or True)

    import system_sl.services.aw_provider as aw_provider
    import system_sl.services.aw_daemon as aw_daemon
    import system_sl.utils.aw_autostart as aw_autostart

    monkeypatch.setattr(aw_daemon, "is_aw_user_enabled", lambda: True)
    monkeypatch.setattr(
        aw_provider, "resolve_mode", lambda settings=None: aw_provider.MODE_EXTERNAL
    )
    monkeypatch.setattr(
        aw_autostart, "restart_now", lambda: restart_calls.append(True) or True
    )

    pc.restart_background_services({"aw"}, live_roles=set(), allow_gui=False)
    assert restart_calls == []
    assert spawned == []


def test_spawn_role_builds_command(monkeypatch, tmp_path):
    appimage = tmp_path / "system-sl-2.0.0-x86_64.AppImage"
    appimage.write_text("image")
    monkeypatch.setattr(pc, "current_app_path", lambda: appimage)
    monkeypatch.setenv("APPIMAGE", str(appimage))
    calls = []

    class FakePopen:
        def __init__(self, argv, **kwargs):
            calls.append((argv, kwargs))

    monkeypatch.setattr(pc.subprocess, "Popen", FakePopen)

    assert pc._spawn_role("notifier") is True
    assert pc._spawn_role("aw") is True
    assert pc._spawn_role("gui") is True
    assert calls[0][0] == [str(appimage), "--bg"]
    assert calls[1][0] == [str(appimage), "--aw-bg"]
    assert calls[2][0] == [str(appimage)]
    assert calls[0][1]["env"]["APPIMAGE"] == str(appimage)


def test_linux_looks_like_our_path(tmp_path):
    current = _appimage(tmp_path, "system-sl-2.0.0-x86_64.AppImage")
    assert pc._looks_like_our_path("/x/system-sl-1.0.0-x86_64.AppImage", current)
    assert pc._looks_like_our_path("/x/system-sl", current)
    assert pc._looks_like_our_path("/x/system-sl.exe", current)
    assert not pc._looks_like_our_path("/x/firefox", current)
