"""Find and terminate stale copies of THE SYSTEM after an update.

An updated AppImage or binary replaces the file on disk, but processes that
were started from the previous version keep running from the old inode (or
the renamed ``.old`` executable on Windows). The autostart notifier
(``--bg``) and the ActivityWatch supervisor (``--aw-bg``) are long-lived, so
without this they keep holding the notifier lock and showing notifications
from the old code.

The scanner is deliberately conservative: it only considers same-user
processes that are recognisably this application (the app executable name or
an ``APPIMAGE`` path), never signals the current process or its ancestors,
and re-checks a process's start time right before killing it so a recycled
PID is not touched.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

_ROLE_FLAGS = {"--bg": "notifier", "--aw-bg": "aw"}
_APPIMAGE_SUFFIX = ".appimage"


@dataclass(frozen=True)
class AppProcess:
    """One live process belonging to this application."""

    pid: int
    role: str
    app_path: str
    exe_path: str = ""
    start_time: float | None = None
    parent_pid: int | None = None
    is_ancestor: bool = False


def _is_windows() -> bool:
    return os.name == "nt" or sys.platform.startswith("win")


def current_process_role(argv: list[str] | None = None) -> str:
    args = sys.argv[1:] if argv is None else argv
    if "--aw-bg" in args:
        return "aw"
    if "--bg" in args:
        return "notifier"
    return "gui"


def current_app_path() -> Path | None:
    """The executable/AppImage this process was launched from, if packaged.

    Source checkouts return None so development runs and the test suite never
    reap each other.
    """
    appimage = os.environ.get("APPIMAGE")
    if appimage:
        return Path(appimage)
    if getattr(sys, "frozen", False):
        return Path(sys.executable)
    return None


def _normalise(path: str | os.PathLike | None) -> str:
    if not path:
        return ""
    raw = str(path)
    if raw.endswith(" (deleted)"):
        raw = raw[: -len(" (deleted)")]
    try:
        resolved = Path(raw).resolve(strict=False)
    except OSError:
        resolved = Path(os.path.abspath(raw))
    text = str(resolved)
    return os.path.normcase(text) if _is_windows() else text


def _same_path(left: str | None, right: str | None) -> bool:
    return bool(left and right and _normalise(left) == _normalise(right))


def _basename_lower(path: str | os.PathLike | None) -> str:
    return Path(str(path or "")).name.lower()


def _looks_like_our_path(path: str | os.PathLike | None, current: Path | None) -> bool:
    if not path:
        return False
    name = _basename_lower(path)
    if not name:
        return False
    if current is not None and _same_path(str(path), str(current)):
        return True
    if _basename_lower(current) and name == _basename_lower(current):
        return True
    if name.endswith(_APPIMAGE_SUFFIX) and "system-sl" in name:
        return True
    # Frozen binary and the .old copy created while updating on Windows.
    if name in {"system-sl", "system-sl.exe"}:
        return True
    if name.startswith("system-sl") and (name.endswith(".exe") or name.endswith(".old")):
        return True
    if name.startswith("system-sl-") and name.endswith(_APPIMAGE_SUFFIX):
        return True
    return False


def _role_from_args(args: list[str] | tuple[str, ...] | str) -> str:
    if isinstance(args, str):
        args = args.split()
    if "--aw-bg" in args:
        return "aw"
    if "--bg" in args:
        return "notifier"
    return "gui"


# ---------------------------------------------------------------------------
# Linux /proc scanning
# ---------------------------------------------------------------------------

def _read_cmdline(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]


def _read_environ(pid: int) -> dict[str, str]:
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return {}
    env: dict[str, str] = {}
    for part in raw.split(b"\0"):
        if b"=" not in part:
            continue
        key, value = part.split(b"=", 1)
        env[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return env


def _read_stat_fields(pid: int) -> list[str] | None:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    # The comm field is wrapped in parentheses and may contain spaces/parens.
    end = raw.rfind(")")
    if end < 0:
        return None
    return raw[end + 2 :].split()


def _boot_time() -> float | None:
    try:
        for line in Path("/proc/stat").read_text(encoding="utf-8").splitlines():
            if line.startswith("btime "):
                return float(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def _linux_start_time(pid: int, boot_time: float | None = None) -> float | None:
    fields = _read_stat_fields(pid)
    if not fields or len(fields) < 20:
        return None
    try:
        ticks = int(fields[19])
        boot = _boot_time() if boot_time is None else boot_time
        if boot is None:
            return None
        hertz = os.sysconf("SC_CLK_TCK")
        return boot + ticks / float(hertz)
    except (ValueError, OSError):
        return None


def _linux_parent_pid(pid: int) -> int | None:
    fields = _read_stat_fields(pid)
    if not fields or len(fields) < 2:
        return None
    try:
        return int(fields[1])
    except ValueError:
        return None


def _linux_ancestors(pid: int) -> set[int]:
    ancestors: set[int] = set()
    seen: set[int] = {pid}
    current = pid
    for _ in range(64):
        parent = _linux_parent_pid(current)
        if parent is None or parent <= 1 or parent in seen:
            break
        ancestors.add(parent)
        seen.add(parent)
        current = parent
    return ancestors


def _linux_is_zombie(pid: int) -> bool:
    fields = _read_stat_fields(pid)
    return bool(fields and fields[0] == "Z")


def _scan_linux(current_path: Path | None) -> list[AppProcess]:
    if not hasattr(os, "getuid"):
        return []
    uid = os.getuid()
    boot = _boot_time()
    ancestors = _linux_ancestors(os.getpid())
    found: list[AppProcess] = []
    try:
        entries = list(os.scandir("/proc"))
    except OSError:
        return []
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == os.getpid():
            continue
        try:
            if entry.stat().st_uid != uid:
                continue
        except OSError:
            continue
        cmdline = _read_cmdline(pid)
        if not cmdline:
            continue
        env = _read_environ(pid)
        app_path = env.get("APPIMAGE")
        if not app_path and _looks_like_our_path(cmdline[0], current_path):
            app_path = cmdline[0]
        if not app_path or not _looks_like_our_path(app_path, current_path):
            continue
        exe_path = ""
        try:
            exe_path = os.readlink(f"/proc/{pid}/exe")
        except OSError:
            pass
        found.append(
            AppProcess(
                pid=pid,
                role=_role_from_args(cmdline),
                app_path=app_path,
                exe_path=exe_path,
                start_time=_linux_start_time(pid, boot),
                parent_pid=_linux_parent_pid(pid),
                is_ancestor=pid in ancestors,
            )
        )
    return found


def _linux_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False
    except OSError:
        return False
    return not _linux_is_zombie(pid)


def _linux_identity_matches(proc: AppProcess) -> bool:
    if not _linux_alive(proc.pid):
        return False
    if proc.start_time is None:
        return True
    current = _linux_start_time(proc.pid)
    if current is None:
        return False
    return abs(current - proc.start_time) < 1.5


def _terminate_linux(proc: AppProcess, timeout: float) -> bool:
    if not _linux_identity_matches(proc):
        return False
    try:
        os.kill(proc.pid, signal.SIGTERM)
    except OSError:
        return False
    deadline = time.monotonic() + max(0.1, timeout)
    while time.monotonic() < deadline:
        if not _linux_alive(proc.pid):
            return True
        if not _linux_identity_matches(proc):
            return False
        time.sleep(0.05)
    if not _linux_identity_matches(proc):
        return False
    try:
        os.kill(proc.pid, signal.SIGKILL)
    except OSError:
        return False
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        if not _linux_alive(proc.pid):
            return True
        time.sleep(0.05)
    return not _linux_alive(proc.pid)


# ---------------------------------------------------------------------------
# Windows process scanning
# ---------------------------------------------------------------------------

_WINDOWS_PROCESS_SCRIPT = r"""
$ErrorActionPreference = 'SilentlyContinue'
$items = @()
Get-CimInstance Win32_Process | Where-Object {
    $_.Name -like 'system-sl*' -or $_.ExecutablePath -like '*system-sl*'
} | ForEach-Object {
    $start = $null
    try {
        if ($_.CreationDate) {
            $start = [int64](([DateTimeOffset]$_.CreationDate).ToUnixTimeSeconds())
        }
    } catch { }
    $items += [pscustomobject]@{
        pid = [int]$_.ProcessId
        ppid = [int]$_.ParentProcessId
        exe = [string]$_.ExecutablePath
        cmd = [string]$_.CommandLine
        start = $start
    }
}
if ($items.Count -gt 0) { $items | ConvertTo-Json -Compress }
"""


def _windows_powershell() -> str | None:
    candidate = shutil.which("powershell") or shutil.which("pwsh")
    if candidate:
        return candidate
    if _is_windows():
        root = os.environ.get("SystemRoot", r"C:\Windows")
        path = Path(root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        if path.is_file():
            return str(path)
    return None


def _windows_ancestors(pid: int) -> set[int]:
    ancestors: set[int] = set()
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        TH32CS_SNAPPROCESS = 0x00000002

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_void_p),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", wintypes.LONG),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        kernel32.Process32FirstW.restype = wintypes.BOOL
        kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        kernel32.Process32NextW.restype = wintypes.BOOL

        snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snapshot and snapshot != wintypes.HANDLE(-1).value:
            try:
                parents: dict[int, int] = {}
                entry = PROCESSENTRY32W()
                entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
                ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
                while ok:
                    parents[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
                    ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
                current = pid
                seen = {pid}
                for _ in range(64):
                    parent = parents.get(current)
                    if not parent or parent <= 4 or parent in seen:
                        break
                    ancestors.add(parent)
                    seen.add(parent)
                    current = parent
            finally:
                kernel32.CloseHandle(snapshot)
    except (AttributeError, ImportError, OSError, TypeError, ValueError):
        pass
    return ancestors


def _scan_windows(current_path: Path | None) -> list[AppProcess]:
    powershell = _windows_powershell()
    if not powershell:
        return []
    kwargs: dict = {
        "capture_output": True,
        "text": True,
        "timeout": 20,
        "check": False,
    }
    if _is_windows():
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-Command", _WINDOWS_PROCESS_SCRIPT],
            **kwargs,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    text = (result.stdout or "").strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return []
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return []
    ancestors = _windows_ancestors(os.getpid())
    found: list[AppProcess] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        try:
            pid = int(item.get("pid") or 0)
            ppid = int(item.get("ppid") or 0) or None
        except (TypeError, ValueError):
            continue
        if pid <= 0 or pid == os.getpid():
            continue
        exe = str(item.get("exe") or "")
        cmd = str(item.get("cmd") or "")
        app_path = exe or (cmd.split()[0] if cmd else "")
        if not app_path or not _looks_like_our_path(app_path, current_path):
            continue
        start = item.get("start")
        try:
            start_time = float(start) if start is not None else None
        except (TypeError, ValueError):
            start_time = None
        found.append(
            AppProcess(
                pid=pid,
                role=_role_from_args(cmd),
                app_path=app_path,
                exe_path=exe,
                start_time=start_time,
                parent_pid=ppid,
                is_ancestor=pid in ancestors,
            )
        )
    return found


def _windows_process_start_time(pid: int) -> float | None:
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        ]
        kernel32.GetProcessTimes.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return None
        try:
            creation = wintypes.FILETIME()
            exit_time = wintypes.FILETIME()
            kernel_time = wintypes.FILETIME()
            user_time = wintypes.FILETIME()
            if not kernel32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_time),
                ctypes.byref(kernel_time),
                ctypes.byref(user_time),
            ):
                return None
            ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
            # 100-ns intervals since 1601-01-01 -> Unix epoch seconds.
            return ticks / 10_000_000.0 - 11_644_473_600.0
        finally:
            kernel32.CloseHandle(handle)
    except (AttributeError, ImportError, OSError, TypeError, ValueError):
        return None


def _windows_identity_matches(proc: AppProcess) -> bool:
    current = _windows_process_start_time(proc.pid)
    if current is None:
        return False
    if proc.start_time is None:
        return True
    return abs(current - proc.start_time) < 2.0


def _terminate_windows(proc: AppProcess, timeout: float) -> bool:
    if not _windows_identity_matches(proc):
        return False
    taskkill = shutil.which("taskkill")
    if not taskkill and _is_windows():
        candidate = (
            Path(os.environ.get("SystemRoot", r"C:\Windows"))
            / "System32"
            / "taskkill.exe"
        )
        if candidate.is_file():
            taskkill = str(candidate)
    if taskkill:
        try:
            kwargs: dict = {"capture_output": True, "timeout": max(5.0, timeout + 5.0), "check": False}
            if _is_windows():
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            result = subprocess.run(
                [taskkill, "/PID", str(int(proc.pid)), "/T", "/F"], **kwargs
            )
            if result.returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateProcess.restype = wintypes.BOOL
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        PROCESS_TERMINATE = 0x0001
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        SYNCHRONIZE = 0x00100000
        handle = kernel32.OpenProcess(
            PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE,
            False,
            int(proc.pid),
        )
        if not handle:
            return False
        try:
            if not kernel32.TerminateProcess(handle, 1):
                return False
            kernel32.WaitForSingleObject(handle, int(max(0.0, timeout) * 1000))
            return True
        finally:
            kernel32.CloseHandle(handle)
    except (AttributeError, ImportError, OSError, TypeError, ValueError):
        return False


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def scan_app_processes(current_path: Path | None = None) -> list[AppProcess]:
    """Return live processes that belong to this application."""
    current = current_path if current_path is not None else current_app_path()
    if current is None:
        return []
    if _is_windows():
        return _scan_windows(current)
    if sys.platform.startswith("linux"):
        return _scan_linux(current)
    return []


def _current_app_mtime(current_path: Path) -> float | None:
    try:
        return current_path.stat().st_mtime
    except OSError:
        return None


def is_stale_process(
    proc: AppProcess,
    current_path: Path | None = None,
    current_mtime: float | None = None,
) -> bool:
    current = current_path if current_path is not None else current_app_path()
    if current is None:
        return False
    if proc.pid == os.getpid() or proc.is_ancestor:
        return False
    if not _looks_like_our_path(proc.app_path, current):
        return False
    candidate = _normalise(proc.app_path)
    mine = _normalise(current)
    if candidate != mine:
        # A different app path is an older/other copy. Keep only when both
        # paths resolve to the same image file (symlinks were normalised).
        return True
    if proc.exe_path.endswith(" (deleted)"):
        return True
    if not Path(proc.app_path).exists():
        return True
    if current_mtime is None:
        current_mtime = _current_app_mtime(current)
    if (
        current_mtime is not None
        and proc.start_time is not None
        and proc.start_time < current_mtime - 1.0
    ):
        return True
    return False


def terminate_process(proc: AppProcess, timeout: float = 3.0) -> bool:
    """Stop one process, re-verifying its identity immediately before killing."""
    if proc.pid == os.getpid() or proc.is_ancestor:
        return False
    try:
        if _is_windows():
            return _terminate_windows(proc, timeout)
        return _terminate_linux(proc, timeout)
    except Exception as exc:  # noqa: BLE001 - best-effort cleanup
        log.debug("Could not terminate stale process %s: %s", proc.pid, exc)
        return False


def _spawn_role(role: str) -> bool:
    app_path = current_app_path()
    if app_path is None:
        return False
    argv = [str(app_path)]
    if role == "notifier":
        argv.append("--bg")
    elif role == "aw":
        argv.append("--aw-bg")
    elif role != "gui":
        return False
    env = dict(os.environ)
    if os.environ.get("APPIMAGE"):
        env["APPIMAGE"] = str(app_path)
    kwargs: dict = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "env": env,
    }
    if _is_windows():
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
        if role in {"notifier", "aw"}:
            flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
        kwargs["creationflags"] = flags
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen(argv, **kwargs)
        return True
    except OSError as exc:
        log.warning("Could not restart %s (%s): %s", role, argv, exc)
        return False


def _should_restart_notifier() -> bool:
    try:
        from system_sl.utils.autostart import CrossPlatformAutostart
        from system_sl.utils.notification_settings import load_notifications_enabled

        return bool(
            load_notifications_enabled()
            and CrossPlatformAutostart("SL-Notifier").is_enabled()
        )
    except Exception:
        return False


def _should_restart_aw(*, was_running: bool = False) -> bool:
    try:
        from system_sl.services.aw_daemon import is_aw_user_enabled
        from system_sl.services.aw_provider import MODE_MANAGED, resolve_mode

        return bool(
            (was_running or is_aw_user_enabled())
            and resolve_mode() == MODE_MANAGED
        )
    except Exception:
        return False


def restart_background_services(
    roles: set[str],
    *,
    live_roles: set[str] | None = None,
    allow_gui: bool = False,
) -> None:
    """Start fresh copies of background services that were just stopped."""
    live = set(live_roles or set())
    if "notifier" in roles and "notifier" not in live and _should_restart_notifier():
        _spawn_role("notifier")
        live.add("notifier")
    # If an AW daemon was running and had to be stopped for the update, it
    # must come back even if login autostart is off: it was running moments
    # ago. ``_should_restart_aw`` still gates the managed/external mode.
    if "aw" in roles and "aw" not in live and _should_restart_aw(was_running=True):
        restarted = False
        try:
            from system_sl.utils.aw_autostart import restart_now

            restarted = bool(restart_now())
        except Exception as exc:  # noqa: BLE001
            log.debug("Could not restart ActivityWatch through autostart: %s", exc)
        if restarted:
            live.add("aw")
        elif "aw" not in live and _spawn_role("aw"):
            live.add("aw")
    if allow_gui and "gui" in roles and "gui" not in live:
        _spawn_role("gui")


def reap_app_processes(
    *,
    include_all_other: bool = False,
    restart_background: bool = True,
    allow_gui_restart: bool = False,
    timeout: float = 3.0,
) -> set[str]:
    """Terminate stale (or, during an update, all other) app processes.

    Returns the set of roles that were terminated.
    """
    current_path = current_app_path()
    if current_path is None:
        return set()
    try:
        processes = scan_app_processes(current_path)
    except Exception:
        log.debug("Could not scan for stale app processes", exc_info=True)
        return set()
    current_role = current_process_role()
    current_mtime = _current_app_mtime(current_path)
    targets: list[AppProcess] = []
    live_roles: set[str] = {current_role}
    for proc in processes:
        if proc.pid == os.getpid() or proc.is_ancestor:
            live_roles.add(proc.role)
            continue
        if include_all_other or is_stale_process(proc, current_path, current_mtime):
            targets.append(proc)
        else:
            live_roles.add(proc.role)
    killed_roles: set[str] = set()
    for proc in targets:
        if terminate_process(proc, timeout):
            killed_roles.add(proc.role)
    if killed_roles:
        log.info(
            "Stopped stale THE SYSTEM processes: %s",
            ", ".join(sorted(killed_roles)),
        )
    if restart_background and killed_roles:
        try:
            restart_background_services(
                killed_roles,
                live_roles=live_roles,
                allow_gui=allow_gui_restart and current_role != "gui",
            )
        except Exception:
            log.debug("Could not restart background services", exc_info=True)
    return killed_roles


def reap_stale_app_processes() -> set[str]:
    """Cleanup entry point used at startup by GUI, notifier and AW daemon."""
    return reap_app_processes(
        include_all_other=False,
        restart_background=True,
        allow_gui_restart=False,
    )


def reap_before_update_relaunch() -> set[str]:
    """Called after the new file is in place, before exec'ing into it."""
    return reap_app_processes(
        include_all_other=True,
        restart_background=True,
        allow_gui_restart=True,
    )
