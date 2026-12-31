"""``system-sl --check-activitywatch``: prove tracking works on this desktop.

A health check that only asks "is a process running?" cannot tell a working
GNOME/KWin integration from one where the compositor extension failed to load
and window titles are silently empty.  This check starts a throw-away server
on a private port and database, runs the real watcher for a few seconds, and
reports the selected backends plus real window/AFK events from the server API.

It is also the bug-report format for a machine we do not own: every field is
plain, serialisable data, and ``--json`` emits exactly that.
"""

from __future__ import annotations

import io
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from system_sl.services import aw_binaries, aw_env
from system_sl.utils import aw_autostart

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_SELECTED = re.compile(r"Selected watcher:\s*(.+)")


def _free_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_json(port: int, path: str, timeout: float = 3.0):
    url = f"http://127.0.0.1:{port}{path}"
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _wait_for_server(port: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            _http_json(port, "/api/0/info", timeout=1)
            return True
        except (OSError, ValueError, urllib.error.URLError):
            time.sleep(0.25)
    return False


def _stop(process: subprocess.Popen | None) -> None:
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def _kwin_available() -> bool:
    for command in ("qdbus6", "qdbus", "dbus-send"):
        binary = shutil.which(command)
        if not binary:
            continue
        try:
            if command == "dbus-send":
                result = subprocess.run(
                    [
                        binary,
                        "--session",
                        "--dest=org.kde.KWin",
                        "--type=method_call",
                        "--print-reply",
                        "/Scripting",
                        "org.freedesktop.DBus.Introspectable.Introspect",
                    ],
                    capture_output=True,
                    timeout=3,
                    check=False,
                )
            else:
                result = subprocess.run(
                    [binary, "org.kde.KWin", "/Scripting"],
                    capture_output=True,
                    timeout=3,
                    check=False,
                )
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode == 0:
            return True
    return False


def _collect_events(port: int) -> dict:
    """Read the last window and AFK events from the throw-away server."""
    result: dict = {"window": [], "afk": [], "buckets": []}
    try:
        buckets = _http_json(port, "/api/0/buckets")
    except (OSError, ValueError, urllib.error.URLError):
        return result
    if not isinstance(buckets, dict):
        return result
    for bucket_id, meta in buckets.items():
        result["buckets"].append(bucket_id)
        bucket_type = str((meta or {}).get("type", ""))
        if bucket_type not in {"currentwindow", "afkstatus"}:
            continue
        try:
            events = _http_json(
                port,
                f"/api/0/buckets/{urllib.parse.quote(bucket_id, safe='')}/events?limit=20",
            )
        except (OSError, ValueError, urllib.error.URLError):
            continue
        if isinstance(events, list):
            key = "window" if bucket_type == "currentwindow" else "afk"
            result[key].extend(events)
    return result


def _latest(events: list) -> dict | None:
    if not events:
        return None
    return max(events, key=lambda item: item.get("timestamp") or item.get("starttime") or "")


def _popen_kwargs(windows: bool) -> dict:
    if windows:
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {"start_new_session": True}


def _windows_backends() -> tuple[str, str]:
    return (
        "Windows Win32 API (aw-watcher-window)",
        "Windows GetLastInputInfo (aw-watcher-afk)",
    )


def _run_probe(session: aw_env.SessionInfo, duration: float) -> dict:
    """Start an isolated server + watcher(s) and collect evidence."""
    windows = aw_env.is_windows()
    binaries = aw_binaries.ensure_binaries()
    report: dict = {
        "binaries": {name: str(path) for name, path in binaries.items()},
        "server_started": False,
        "watcher_started": False,
        "window_backend": "",
        "idle_backend": "",
        "window_event": None,
        "afk_event": None,
        "buckets": [],
        "log": "",
        "errors": [],
        "reused_live_tracker": None,
    }

    # Never start a second live watcher next to one that is already running.
    # On KDE the watcher registers a fixed KWin scripting name; a second
    # instance cannot take it and aborts, which would report a failure the
    # machine does not have.  On Windows two window/AFK watchers would create
    # duplicate heartbeats and fight over input.
    live_port = _live_daemon_port()
    if live_port is not None:
        time.sleep(min(2.0, max(0.5, duration)))
        events = _collect_events(live_port)
        window = _latest(events["window"])
        afk = _latest(events["afk"])
        report["reused_live_tracker"] = live_port
        report["server_started"] = True
        report["watcher_started"] = True
        if windows:
            report["window_backend"], report["idle_backend"] = _windows_backends()
        report["window_event"] = window.get("data") if window else None
        report["afk_event"] = afk.get("data") if afk else None
        report["buckets"] = events["buckets"]
        report["log"] = (
            f"Reused the already-running tracker on port {live_port}; "
            "no second server or watcher was started."
        )
        return report

    server_bin = binaries.get(aw_binaries.server_binary_name())
    if windows:
        window_bin = binaries.get(aw_binaries.window_watcher_binary_name())
        afk_bin = binaries.get(aw_binaries.afk_watcher_binary_name())
        watcher_bin = None
        missing = (
            server_bin is None or window_bin is None or afk_bin is None
        )
    else:
        watcher_bin = binaries.get(aw_binaries.window_watcher_binary_name())
        window_bin = afk_bin = None
        missing = server_bin is None or watcher_bin is None
    if missing:
        report["errors"].append("Bundled ActivityWatch binaries are missing.")
        return report

    port = _free_port()
    report["port"] = port
    env = dict(os.environ)
    env.update(aw_env.session_environment(session))
    popen_kwargs = _popen_kwargs(windows)

    with tempfile.TemporaryDirectory(prefix="system-sl-awcheck-") as temporary:
        temporary_path = Path(temporary)
        database = temporary_path / "sqlite.db"
        server_log = temporary_path / "server.log"
        watcher_log = temporary_path / "watcher.log"
        window_log = temporary_path / "window.log"
        afk_log = temporary_path / "afk.log"
        report["database"] = str(database)

        server: subprocess.Popen | None = None
        watcher: subprocess.Popen | None = None
        window_proc: subprocess.Popen | None = None
        afk_proc: subprocess.Popen | None = None
        try:
            with open(server_log, "wb") as out:
                server = subprocess.Popen(
                    [
                        str(server_bin),
                        "--host",
                        "127.0.0.1",
                        "--port",
                        str(port),
                        "--dbpath",
                        str(database),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    env=env,
                    **popen_kwargs,
                )
            report["server_started"] = _wait_for_server(port, timeout=20)
            if not report["server_started"]:
                report["errors"].append("aw-server-rust did not answer within 20s.")
                report["log"] = _read_text(server_log)
                return report

            if windows:
                aw_env.prepare_watcher_runtime_dirs()
                with open(window_log, "wb") as window_out:
                    window_proc = subprocess.Popen(
                        [
                            str(window_bin),
                            "--host",
                            "127.0.0.1",
                            "--port",
                            str(port),
                            "--poll-time",
                            "1",
                            "--verbose",
                        ],
                        stdin=subprocess.DEVNULL,
                        stdout=window_out,
                        stderr=subprocess.STDOUT,
                        env=env,
                        **popen_kwargs,
                    )
                with open(afk_log, "wb") as afk_out:
                    afk_proc = subprocess.Popen(
                        [
                            str(afk_bin),
                            "--host",
                            "127.0.0.1",
                            "--port",
                            str(port),
                            "--timeout",
                            "5",
                            "--poll-time",
                            "1",
                            "--verbose",
                        ],
                        stdin=subprocess.DEVNULL,
                        stdout=afk_out,
                        stderr=subprocess.STDOUT,
                        env=env,
                        **popen_kwargs,
                    )
                report["watcher_started"] = (
                    window_proc.poll() is None and afk_proc.poll() is None
                )
                if report["watcher_started"]:
                    report["window_backend"], report["idle_backend"] = (
                        _windows_backends()
                    )
                # The official watchers pre-merge heartbeats in aw-client and
                # only flush a merged event every ``commit_interval`` seconds
                # (10s by default). Stopping at the default 10s probe length
                # can kill them just before the first flush. Wait for both
                # events (or a short grace beyond the requested duration).
                deadline = time.monotonic() + max(1.0, duration) + 5.0
                while time.monotonic() < deadline:
                    events = _collect_events(port)
                    if _latest(events["window"]) and _latest(events["afk"]):
                        break
                    time.sleep(0.5)
                _stop(window_proc)
                window_proc = None
                _stop(afk_proc)
                afk_proc = None
            else:
                with open(watcher_log, "wb") as out:
                    watcher = subprocess.Popen(
                        [
                            str(watcher_bin),
                            "--host",
                            "127.0.0.1",
                            "--port",
                            str(port),
                            "--idle-timeout",
                            "5",
                            "--poll-time-window",
                            "1",
                            "-vv",
                        ],
                        stdin=subprocess.DEVNULL,
                        stdout=out,
                        stderr=subprocess.STDOUT,
                        env=env,
                        **popen_kwargs,
                    )
                report["watcher_started"] = watcher.poll() is None
                # A wlroots compositor only sends an ``activated`` state when
                # focus changes. Nudge the current (or first visible) window
                # once; if the watcher still has no window, force a focus cycle
                # so a compositor that omits the initial state still records one.
                time.sleep(2.0)
                aw_env.nudge_focused_window(session)
                probe_wait = max(1.0, (duration - 2.0) / 2)
                time.sleep(probe_wait)
                if not _collect_events(port)["window"]:
                    aw_env.nudge_focused_window(session, force=True)
                time.sleep(max(1.0, duration - 2.0 - probe_wait))
                _stop(watcher)
                watcher = None

            events = _collect_events(port)
            window = _latest(events["window"])
            afk = _latest(events["afk"])
            report["window_event"] = window.get("data") if window else None
            report["afk_event"] = afk.get("data") if afk else None
            report["buckets"] = events["buckets"]

            if windows:
                log = _read_text(window_log) + _read_text(afk_log)
                report["log"] = log
            else:
                log = _read_text(watcher_log)
                report["log"] = log
                for line in log.splitlines():
                    match = _SELECTED.search(_ANSI.sub("", line))
                    if not match:
                        continue
                    selected = match.group(1).strip()
                    if "window" in selected.lower() and not report["window_backend"]:
                        report["window_backend"] = selected
                    elif (
                        "idle" in selected.lower() or "afk" in selected.lower()
                    ) and not report["idle_backend"]:
                        report["idle_backend"] = selected
        except OSError as exc:
            report["errors"].append(f"Could not start the probe: {exc}")
        finally:
            _stop(watcher)
            _stop(window_proc)
            _stop(afk_proc)
            _stop(server)
            if windows:
                if not report.get("log"):
                    report["log"] = _read_text(window_log) + _read_text(afk_log)
            else:
                if not report.get("log"):
                    report["log"] = _read_text(watcher_log)
            if not report["server_started"]:
                report["log"] += _read_text(server_log)
    return report


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-12000:]
    except OSError:
        return ""


def _environment_report() -> dict:
    session = aw_env.detect_session()
    status = aw_env.support_status()
    windows = aw_env.is_windows()
    return {
        "platform": sys.platform,
        "arch": aw_env.arch_key()
        or (
            os.uname().machine
            if hasattr(os, "uname")
            else platform.machine()
        ),
        "libc": aw_env.libc_description(),
        "systemd_user": aw_env.systemd_user_available(),
        "session_type": session.session_type,
        "desktop": session.desktop,
        "compositor": session.compositor,
        "source": session.source,
        "supported": status.supported,
        "support_reason": status.reason,
        "autostart": aw_autostart.mechanism(session),
        "autostart_enabled": aw_autostart.is_enabled(),
        "autostart_active": aw_autostart.is_active(),
        "unit": (
            aw_autostart.windows_entry_description()
            if windows
            else str(aw_autostart.unit_path())
        ),
        "xdg_entry": "" if windows else str(aw_autostart.xdg_entry_path()),
        "port": aw_daemon_config().get("port"),
        "database": aw_daemon_config().get("db_path"),
        "upstream_activitywatch": _upstream_running(),
        "kwin_available": _kwin_available() if session.is_kde else None,
        "gnome_extension": None,
    }


def aw_daemon_config() -> dict:
    # Imported lazily: importing aw_daemon pulls in the supervisor, and the
    # check must also work on a machine where that module cannot run.
    from system_sl.services.aw_daemon import runtime_config

    try:
        return runtime_config()
    except Exception:
        return {}


def _upstream_running() -> bool:
    try:
        with urllib.request.urlopen("http://127.0.0.1:5600/api/0/info", timeout=1) as response:
            return response.status == 200
    except Exception:
        return False


def _live_daemon_port() -> int | None:
    """Port of THE SYSTEM's tracker when it is already running, else None."""
    from system_sl.services.aw_daemon import activitywatch_status, is_aw_server_alive

    try:
        status = activitywatch_status()
    except Exception:
        return None
    if not status.get("daemon_running"):
        return None
    port = status.get("port")
    if isinstance(port, int) and is_aw_server_alive(port):
        return port
    return None


def _gnome_extension_status() -> str:
    from system_sl.services.aw_daemon import ensure_gnome_wayland_extension

    try:
        return ensure_gnome_wayland_extension()
    except Exception as exc:  # pragma: no cover - defensive
        return f"error: {exc}"


def run_check(duration: float = 10.0) -> dict:
    environment = _environment_report()
    session = aw_env.detect_session()
    binaries = aw_binaries.binary_report()
    probe = _run_probe(session, duration)
    environment["binaries"] = binaries
    environment["probe"] = {key: value for key, value in probe.items() if key != "log"}
    environment["log_tail"] = probe.get("log", "")[-4000:]

    if session.is_gnome and session.is_wayland:
        environment["gnome_extension"] = _gnome_extension_status()

    problems: list[str] = []
    warnings: list[str] = []
    if not environment["supported"]:
        problems.append(environment["support_reason"] or "Unsupported configuration.")
    reused = probe.get("reused_live_tracker")
    if not probe.get("server_started"):
        problems.append("The ActivityWatch server did not start.")
    if not probe.get("watcher_started"):
        problems.append("The ActivityWatch watcher did not start.")
    if not probe.get("window_backend"):
        if reused:
            warnings.append(
                f"Reused the tracker already running on port {reused}; the "
                "active-window backend was not re-detected."
            )
        else:
            problems.append("No active-window backend was selected.")
    if not probe.get("idle_backend"):
        if reused:
            warnings.append(
                "Reused the already-running tracker; the idle/AFK backend was "
                "not re-detected."
            )
        else:
            problems.append("No idle/AFK backend was selected.")
    if probe.get("window_event") is None:
        if reused:
            warnings.append(
                "The tracker already running has recorded no window event; "
                "switch windows and run the check again."
            )
        else:
            problems.append(
                "The watcher recorded no window event. If a backend was selected, "
                "its compositor integration may have failed to load."
            )
    if probe.get("afk_event") is None:
        warnings.append("No AFK event was recorded; idle detection is unconfirmed.")
    if environment.get("gnome_extension") == "missing":
        problems.append("The GNOME Focused Window extension is not installed.")
    elif environment.get("gnome_extension") == "needs_relogin":
        warnings.append("The GNOME extension is installed; log out and back in once.")
    if session.is_kde and environment.get("kwin_available") is False:
        warnings.append(
            "org.kde.KWin /Scripting is not reachable; KWin window titles may be empty."
        )
    if environment.get("upstream_activitywatch"):
        warnings.append(
            "Upstream ActivityWatch is also running on port 5600; it records "
            "separately from THE SYSTEM's tracker."
        )
    if environment.get("autostart") == "manual":
        warnings.append(
            "This desktop needs one manual autostart line: "
            + aw_env.manual_autostart_hint()
        )

    environment["problems"] = problems
    environment["warnings"] = warnings
    environment["ok"] = not problems
    return environment


def _print_human(report: dict) -> None:
    probe = report.get("probe", {})
    print("ActivityWatch check")
    print("=" * 19)
    print(f"Platform  : {report['platform']} {report['arch']} ({report['libc']})")
    print(
        "Session   : "
        f"{report['session_type'] or 'unknown'} / "
        f"{report['desktop'] or 'unknown desktop'} / "
        f"{report['compositor'] or 'unknown compositor'}"
    )
    print(
        "Autostart : "
        f"{report['autostart']} "
        f"({'enabled' if report['autostart_enabled'] else 'not enabled'}, "
        f"{'active' if report['autostart_active'] else 'inactive'})"
    )
    if str(report.get("platform", "")).startswith("win"):
        print(f"Entry     : {report['unit']}")
    else:
        print(f"Unit      : {report['unit']}")
    print(f"Port      : {report.get('port') or 'unset'}")
    print(f"Database  : {report.get('database') or 'unset'}")
    for name, entry in report.get("binaries", {}).items():
        print(f"Binary    : {name} {entry['version']} sha256={entry['sha256'][:16]}…")
    print(
        "Upstream  : "
        + ("running on 5600 (records separately)" if report.get("upstream_activitywatch") else "not running")
    )
    if report.get("gnome_extension"):
        print(f"GNOME ext : {report['gnome_extension']}")
    print()
    print(f"Window backend : {probe.get('window_backend') or 'none'}")
    print(f"Idle backend   : {probe.get('idle_backend') or 'none'}")
    print(f"Window event   : {json.dumps(probe.get('window_event'), ensure_ascii=False)}")
    print(f"AFK event      : {json.dumps(probe.get('afk_event'), ensure_ascii=False)}")
    print()
    for warning in report.get("warnings", []):
        print(f"WARNING: {warning}")
    for problem in report.get("problems", []):
        print(f"FAIL: {problem}")
    if not report.get("problems"):
        print("Result: PASS")
    else:
        print("Result: FAIL")


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    as_json = "--json" in argv
    duration = 10.0
    report_path: str | None = None
    for index, arg in enumerate(argv):
        if arg == "--check-activitywatch-json":
            as_json = True
        if arg == "--check-activitywatch" and index + 1 < len(argv):
            candidate = argv[index + 1]
            if not candidate.startswith("-"):
                report_path = candidate
        if arg == "--check-activitywatch-seconds" and index + 1 < len(argv):
            duration = float(argv[index + 1])
    report = run_check(duration=duration)
    if as_json:
        text = json.dumps(report, indent=2, ensure_ascii=False, default=str)
    else:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            _print_human(report)
            if report.get("problems") and report.get("log_tail"):
                print("\nWatcher log (tail):")
                print(report["log_tail"])
        text = buffer.getvalue().rstrip("\n")
    if report_path:
        try:
            Path(report_path).write_text(text + "\n", encoding="utf-8")
        except OSError as exc:
            print(f"Could not write report to {report_path}: {exc}", file=sys.stderr)
    print(text)
    return 0 if report.get("ok") else 1
