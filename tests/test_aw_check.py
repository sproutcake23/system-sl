"""The support command that proves tracking works on a real desktop."""

import json

from system_sl.services import aw_check, aw_env


def test_latest_picks_the_newest_event():
    events = [
        {"timestamp": "2026-01-01T10:00:00Z", "data": {"title": "old"}},
        {"timestamp": "2026-01-01T10:00:05Z", "data": {"title": "new"}},
        {"starttime": "2026-01-01T09:00:00Z", "data": {"title": "other"}},
    ]
    assert aw_check._latest(events)["data"]["title"] == "new"
    assert aw_check._latest([]) is None


def test_collect_events_separates_window_and_afk(monkeypatch):
    responses = {
        "/api/0/buckets": {
            "aw-watcher-window_host": {"type": "currentwindow"},
            "aw-watcher-afk_host": {"type": "afkstatus"},
            "other": {"type": "web.tab.current"},
        },
        "/api/0/buckets/aw-watcher-window_host/events?limit=20": [
            {"timestamp": "2026-01-01T10:00:00Z", "data": {"app": "foot"}}
        ],
        "/api/0/buckets/aw-watcher-afk_host/events?limit=20": [
            {"timestamp": "2026-01-01T10:00:01Z", "data": {"status": "not-afk"}}
        ],
    }

    monkeypatch.setattr(aw_check, "_http_json", lambda port, path, timeout=3.0: responses[path])

    result = aw_check._collect_events(1234)
    assert result["buckets"] == [
        "aw-watcher-window_host",
        "aw-watcher-afk_host",
        "other",
    ]
    assert result["window"][0]["data"]["app"] == "foot"
    assert result["afk"][0]["data"]["status"] == "not-afk"


def test_collect_events_tolerates_an_unreachable_server(monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr(aw_check, "_http_json", fail)
    assert aw_check._collect_events(1234) == {"window": [], "afk": [], "buckets": []}


def test_print_human_reports_pass(capsys):
    report = {
        "platform": "linux",
        "arch": "x86_64",
        "libc": "glibc 2.44",
        "session_type": "wayland",
        "desktop": "sway:wlroots",
        "compositor": "sway",
        "autostart": "systemd-user",
        "autostart_enabled": True,
        "autostart_active": True,
        "unit": "/home/me/.config/systemd/user/sl-activitywatch.service",
        "port": 5611,
        "database": "/home/me/.local/share/system-sl/activitywatch/sqlite.db",
        "binaries": {
            "aw-server-rust": {
                "version": "aw-server 0.14.0",
                "sha256": "a" * 64,
            }
        },
        "probe": {
            "window_backend": "Wayland window (wlr-foreign-toplevel-management-unstable-v1)",
            "idle_backend": "Wayland idle (ext-idle-notify-v1)",
            "window_event": {"app": "foot", "title": "shell"},
            "afk_event": {"status": "not-afk"},
        },
        "warnings": [],
        "problems": [],
    }
    aw_check._print_human(report)
    output = capsys.readouterr().out
    assert "Result: PASS" in output
    assert "Wayland window" in output


def test_print_human_reports_failure(capsys):
    report = {
        "platform": "linux",
        "arch": "x86_64",
        "libc": "glibc 2.44",
        "session_type": "wayland",
        "desktop": "gnome",
        "compositor": "gnome",
        "autostart": "systemd-user",
        "autostart_enabled": False,
        "autostart_active": False,
        "unit": "/unit",
        "binaries": {},
        "probe": {"window_event": None, "afk_event": None},
        "warnings": ["No AFK event was recorded"],
        "problems": ["No active-window backend was selected."],
    }
    aw_check._print_human(report)
    output = capsys.readouterr().out
    assert "Result: FAIL" in output
    assert "FAIL: No active-window backend" in output


def test_main_json_returns_nonzero_on_failure(monkeypatch, capsys):
    monkeypatch.setattr(
        aw_check, "run_check", lambda duration=10.0: {"ok": False, "problems": ["x"]}
    )
    assert aw_check.main(["--check-activitywatch", "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False


def test_run_probe_reuses_a_running_tracker(monkeypatch):
    """A live tracker must be read, not raced with a second watcher."""
    monkeypatch.setattr(aw_check.aw_binaries, "ensure_binaries", lambda **kwargs: {})
    monkeypatch.setattr(aw_check, "_live_daemon_port", lambda: 5678)
    monkeypatch.setattr(
        aw_check,
        "_collect_events",
        lambda port: {
            "window": [{"timestamp": "t1", "data": {"app": "kitty"}}],
            "afk": [{"timestamp": "t0", "data": {"status": "not-afk"}}],
            "buckets": ["aw-watcher-window_host", "aw-watcher-afk_host"],
        },
    )

    def explode(*args, **kwargs):
        raise AssertionError("a second tracker must not be started")

    monkeypatch.setattr(aw_check.subprocess, "Popen", explode)

    report = aw_check._run_probe(aw_env.SessionInfo(), 0.5)
    assert report["reused_live_tracker"] == 5678
    assert report["server_started"] and report["watcher_started"]
    assert report["window_event"] == {"app": "kitty"}
    assert report["afk_event"] == {"status": "not-afk"}


def test_popen_kwargs_platform_flags(monkeypatch):
    monkeypatch.setattr(
        aw_check.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False
    )
    assert aw_check._popen_kwargs(True) == {"creationflags": 0x08000000}
    assert aw_check._popen_kwargs(False) == {"start_new_session": True}


def test_run_probe_windows_starts_server_and_two_watchers(monkeypatch, tmp_path):
    from pathlib import Path

    monkeypatch.setattr(aw_check.sys, "platform", "win32")
    monkeypatch.setattr(
        aw_check.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False
    )
    binaries = {
        "aw-server-rust.exe": Path("/aw/aw-server-rust.exe"),
        "aw-watcher-window.exe": Path("/aw/aw-watcher-window.exe"),
        "aw-watcher-afk.exe": Path("/aw/aw-watcher-afk.exe"),
    }
    monkeypatch.setattr(aw_check.aw_binaries, "ensure_binaries", lambda **k: binaries)
    monkeypatch.setattr(aw_check, "_live_daemon_port", lambda: None)
    monkeypatch.setattr(aw_check, "_free_port", lambda: 4321)
    monkeypatch.setattr(aw_check, "_wait_for_server", lambda port, timeout: True)
    monkeypatch.setattr(aw_check.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(aw_env, "prepare_watcher_runtime_dirs", lambda: None)
    monkeypatch.setattr(
        aw_check,
        "_collect_events",
        lambda port: {
            "window": [
                {
                    "timestamp": "2026-01-01T10:00:00Z",
                    "data": {"app": "Code.exe", "title": "main.py"},
                }
            ],
            "afk": [
                {
                    "timestamp": "2026-01-01T10:00:01Z",
                    "data": {"status": "not-afk"},
                }
            ],
            "buckets": ["aw-watcher-window_host", "aw-watcher-afk_host"],
        },
    )

    launched = []

    class FakePopen:
        def __init__(self, args, **kwargs):
            self.args = args
            self.kwargs = kwargs
            self.returncode = None
            self.terminated = False
            launched.append(self)

        def poll(self):
            return self.returncode

        def terminate(self):
            self.terminated = True
            self.returncode = 0

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            self.terminate()

    monkeypatch.setattr(aw_check.subprocess, "Popen", FakePopen)
    session = aw_env.SessionInfo(
        session_type="windows", desktop="windows", compositor="windows"
    )
    report = aw_check._run_probe(session, 1.0)
    assert report["errors"] == []
    assert report["server_started"] is True
    assert report["watcher_started"] is True
    assert report["window_backend"] == "Windows Win32 API (aw-watcher-window)"
    assert report["idle_backend"] == "Windows GetLastInputInfo (aw-watcher-afk)"
    assert report["window_event"] == {"app": "Code.exe", "title": "main.py"}
    assert report["afk_event"] == {"status": "not-afk"}
    assert len(launched) == 3
    assert "aw-server-rust.exe" in launched[0].args[0]
    assert launched[1].args[1:] == [
        "--host",
        "127.0.0.1",
        "--port",
        "4321",
        "--poll-time",
        "1",
        "--verbose",
    ]
    assert launched[2].args[1:] == [
        "--host",
        "127.0.0.1",
        "--port",
        "4321",
        "--timeout",
        "5",
        "--poll-time",
        "1",
        "--verbose",
    ]
    for process in launched:
        assert process.kwargs["creationflags"] == 0x08000000
        assert "start_new_session" not in process.kwargs
    assert all(process.terminated for process in launched)


def test_environment_report_windows_uses_registry_entry(monkeypatch):
    monkeypatch.setattr(aw_check.sys, "platform", "win32")
    session = aw_env.SessionInfo(
        session_type="windows", desktop="windows", compositor="windows"
    )
    monkeypatch.setattr(aw_check.aw_env, "detect_session", lambda: session)
    monkeypatch.setattr(
        aw_check.aw_env,
        "support_status",
        lambda: aw_env.SupportStatus(True, "", "x86_64", "Windows", False),
    )
    monkeypatch.setattr(aw_check.aw_autostart, "mechanism", lambda session=None: "registry-startup")
    monkeypatch.setattr(aw_check.aw_autostart, "is_enabled", lambda: True)
    monkeypatch.setattr(aw_check.aw_autostart, "is_active", lambda: False)
    monkeypatch.setattr(
        aw_check.aw_autostart,
        "windows_entry_description",
        lambda: r"HKCU\Software\Microsoft\Windows\CurrentVersion\Run\SL-ActivityWatch",
    )
    monkeypatch.setattr(aw_check, "aw_daemon_config", lambda: {"port": 5611})
    monkeypatch.setattr(aw_check, "_upstream_running", lambda: False)
    report = aw_check._environment_report()
    assert report["platform"] == "win32"
    assert report["unit"].startswith("HKCU\\Software")
    assert report["xdg_entry"] == ""
    assert report["autostart"] == "registry-startup"
    assert report["kwin_available"] is None


def test_main_writes_report_file(monkeypatch, capsys, tmp_path):
    report = {"ok": True, "problems": [], "warnings": []}
    monkeypatch.setattr(aw_check, "run_check", lambda duration=10.0: report)
    target = tmp_path / "aw-report.json"
    assert (
        aw_check.main(
            ["--check-activitywatch", str(target), "--json"]
        )
        == 0
    )
    assert '"ok": true' in target.read_text()
    assert '"ok": true' in capsys.readouterr().out
