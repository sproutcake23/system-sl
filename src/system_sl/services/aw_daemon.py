"""Supervise the managed ActivityWatch server and watcher(s).

The public entry point is ``system-sl --aw-bg``.  On Linux it is started by a
systemd user unit (or an XDG autostart entry on non-systemd desktops), which
means it may run before the compositor, without ``WAYLAND_DISPLAY``/``DISPLAY``
in its environment and, on a shared laptop, as one of several users.  On
Windows it is registered in the per-user Registry ``Run`` key and supervises
the official ``aw-watcher-window.exe`` and ``aw-watcher-afk.exe`` instead of
``aw-awatcher``.

Everything here is therefore explicit:

* an exclusive lock makes the daemon a true singleton per user;
* the session is discovered and waited for instead of assumed;
* the port and SQLite file are per user, so two accounts never share a DB;
* the managed binaries are installed and checksum-verified per user;
* stale PID files are validated against the live process identity
  (``/proc/<pid>/cmdline`` on Linux, Win32 process image on Windows).
"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from system_sl.services import aw_binaries, aw_env
from system_sl.utils import aw_autostart
from system_sl.utils.private_paths import harden_permissions

log = logging.getLogger(__name__)

# Verbose debug flags (set via env var DEBUG_AW=1 to enable)
_DEBUG = os.environ.get("DEBUG_AW", "0") == "1"

DEFAULT_IDLE_TIMEOUT = 180
# Pauses shorter than this stay inside one focus session. The Activity window
# exposes it in Settings; the store reads it back through configured_break_minutes.
DEFAULT_BREAK_MINUTES = 10
SERVER_START_TIMEOUT = 30.0
PORT_RANGE_START = 5601
PORT_RANGE_END = 5699
MAX_RESTART_DELAY = 60.0

EXT_UUID = "focused-window-dbus@flexagoon.com"
DBUS_OBJECT_PATH = "/org/gnome/shell/extensions/FocusedWindow"

def _is_windows() -> bool:
    return sys.platform.startswith("win") or os.name == "nt"


def default_config_dir() -> Path:
    if _is_windows():
        base = os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming"
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "system-sl"


CONFIG_DIR = default_config_dir()
SETTINGS_FILE = CONFIG_DIR / "aw_settings.json"
PID_FILE = CONFIG_DIR / "aw_daemon.pid"
LOCK_FILE = CONFIG_DIR / "aw_daemon.lock"

_lock_handle = None
_lock_kind: str | None = None
_settings_lock = threading.Lock()


def dprint(msg: str, *args) -> None:
    """Print debug state to stderr if DEBUG_AW=1."""
    if _DEBUG:
        timestamp = time.strftime("%H:%M:%S")
        print(f"[AW-DEBUG {timestamp}] {msg % args if args else msg}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Settings and runtime configuration
# ---------------------------------------------------------------------------

def _read_settings() -> dict:
    if not SETTINGS_FILE.exists():
        return {}
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        dprint("Could not read %s: %s", SETTINGS_FILE, exc)
        return {}
    return data if isinstance(data, dict) else {}


@contextmanager
def _settings_file_lock():
    """Serialize settings read-modify-write across processes (and threads)."""
    lock_path = SETTINGS_FILE.with_name(SETTINGS_FILE.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+b")
    locked = False
    try:
        windows_first = _is_windows()
        if windows_first:
            try:
                import msvcrt

                # msvcrt locks a byte range; make sure the byte exists.
                handle.seek(0)
                if handle.read(1) == b"":
                    handle.seek(0)
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                locked = "msvcrt"
            except ImportError:
                try:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                    locked = "fcntl"
                except ImportError:
                    locked = ""
            except Exception:
                locked = ""
        if not locked and not windows_first:
            try:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                locked = "fcntl"
            except ImportError:
                locked = ""
        yield
    finally:
        try:
            if locked == "fcntl":
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            elif locked == "msvcrt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except Exception:
            pass
        handle.close()


def _write_settings(values: dict) -> None:
    with _settings_lock:
        SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        with _settings_file_lock():
            data = _read_settings()
            data.update(values)
            text = json.dumps(data, indent=2) + "\n"
            fd, staging = tempfile.mkstemp(
                prefix=f".{SETTINGS_FILE.name}.",
                suffix=".tmp",
                dir=str(SETTINGS_FILE.parent),
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    fd = -1
                    handle.write(text)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.chmod(staging, 0o600)
                os.replace(staging, SETTINGS_FILE)
            except BaseException:
                if fd != -1:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                try:
                    os.unlink(staging)
                except OSError:
                    pass
                raise


def load_aw_settings() -> dict:
    """Public read of the ActivityWatch settings file (provider facade)."""
    return _read_settings()


def update_aw_settings(values: dict) -> None:
    """Public merge-write of the ActivityWatch settings file (provider facade)."""
    _write_settings(values)


def is_aw_user_enabled() -> bool:
    """Defaults to True on supported Linux and Windows installs.

    The user explicitly asked for default-on behaviour for now. Unsupported
    platforms return False so the GUI does not offer a toggle that cannot do
    anything.
    """
    if not (sys.platform.startswith("linux") or _is_windows()):
        return False
    enabled = _read_settings().get("enabled", True)
    return bool(enabled)


def set_aw_user_enabled(enabled: bool) -> None:
    _write_settings({"enabled": bool(enabled)})
    dprint("Set ActivityWatch user enabled to: %s", enabled)


def configured_break_minutes() -> int:
    """How long a gap must be before it counts as a break, in minutes.

    Read-only: the Activity window calls this on every refresh, and the
    setting file must not be rewritten just because a window opened.
    """
    try:
        value = int(_read_settings().get("break_minutes") or DEFAULT_BREAK_MINUTES)
    except (TypeError, ValueError):
        value = DEFAULT_BREAK_MINUTES
    return max(1, min(120, value))


def set_break_minutes(minutes: int) -> int:
    """Persist the break threshold and return the clamped value."""
    value = max(1, min(120, int(minutes)))
    _write_settings({"break_minutes": value})
    dprint("Set ActivityWatch break threshold to: %s minutes", value)
    return value


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _port_seed() -> int:
    if not _is_windows() and hasattr(os, "getuid"):
        try:
            return int(os.getuid())
        except OSError:
            pass
    identity = (
        os.environ.get("USERNAME")
        or os.environ.get("USER")
        or os.environ.get("LOGNAME")
        or ""
    )
    if not identity:
        try:
            identity = str(Path.home())
        except Exception:
            identity = ""
    digest = hashlib.sha256(identity.encode("utf-8", "replace")).digest()
    return int.from_bytes(digest[:4], "big")


def default_port() -> int:
    """A stable per-user port, deliberately away from upstream's 5600."""
    return PORT_RANGE_START + (_port_seed() % 99)


def configured_port() -> int | None:
    """The port already chosen for this user, without allocating a new one.

    Read-only so the Activity window can find the server without causing the
    settings file to be rewritten on every refresh.
    """
    try:
        port = int(_read_settings().get("port") or 0)
    except (TypeError, ValueError):
        return None
    return port if 1024 <= port <= 65535 else None


def allocate_port(preferred: int | None = None) -> int:
    """Pick a port that is free, or already serving ActivityWatch.

    Port 5600 is what upstream ActivityWatch uses. Sharing it would make two
    independent trackers fight over one server, so it is never selected.
    """
    candidates: list[int] = []
    if preferred and 1024 <= int(preferred) <= 65535:
        candidates.append(int(preferred))
    candidates.append(default_port())
    candidates.extend(range(PORT_RANGE_START, PORT_RANGE_END + 1))
    for port in candidates:
        if port == 5600:
            continue
        # Probe the cheap socket first; only pay for an HTTP request when the
        # port is occupied, to detect an ActivityWatch server already running.
        if _port_free(port) or is_aw_server_alive(port):
            return port
    # Extremely unlikely; let the OS choose and persist it.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def runtime_config() -> dict:
    """Return (and persist) the per-user port, database and idle timeout."""
    settings = _read_settings()
    port = allocate_port(settings.get("port"))
    database = Path(settings.get("db_path") or aw_binaries.database_path()).expanduser()
    database.parent.mkdir(parents=True, exist_ok=True)
    idle = settings.get("idle_timeout", DEFAULT_IDLE_TIMEOUT)
    try:
        idle = max(5, int(idle))
    except (TypeError, ValueError):
        idle = DEFAULT_IDLE_TIMEOUT
    changed = {
        "port": port,
        "db_path": str(database),
        "idle_timeout": idle,
    }
    if any(settings.get(key) != value for key, value in changed.items()):
        _write_settings(changed)
    return changed


def is_aw_server_alive(port: int | None = None) -> bool:
    if port is None:
        port = _read_settings().get("port") or default_port()
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{int(port)}/api/0/info", timeout=1
        ) as response:
            return response.status == 200
    except Exception as exc:
        dprint("Server alive check on port %s failed: %s", port, exc)
        return False


def upstream_activitywatch_running() -> bool:
    """True when the user also runs upstream ActivityWatch on its default port."""
    return is_aw_server_alive(5600)


# ---------------------------------------------------------------------------
# Process identity
# ---------------------------------------------------------------------------

def _read_cmdline(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]


def _windows_process_image(pid: int) -> str | None:
    """Live Windows process image path, or None when absent/unqueryable."""
    if pid <= 0:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.DWORD,
        ]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
        )
        if not handle:
            return None
        try:
            exit_code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return None
            if exit_code.value != STILL_ACTIVE:
                return None
            size = wintypes.DWORD(32768)
            buffer = ctypes.create_unicode_buffer(size.value)
            if not kernel32.QueryFullProcessImageNameW(
                handle, 0, buffer, ctypes.byref(size)
            ):
                return None
            return buffer.value or None
        finally:
            kernel32.CloseHandle(handle)
    except (AttributeError, ImportError, OSError, TypeError, ValueError):
        return None


def _windows_terminate_process(
    pid: int, timeout: float = 5.0, *, tree: bool = False
) -> bool:
    """Terminate a Windows process without os.kill (which kills on Windows).

    With ``tree=True`` the whole child tree is terminated first, so stopping
    the supervisor does not leave orphaned server/watcher processes behind.
    """
    if pid <= 0:
        return False
    if tree:
        taskkill = shutil.which("taskkill")
        if not taskkill and os.name == "nt":
            candidate = (
                Path(os.environ.get("SystemRoot", r"C:\Windows"))
                / "System32"
                / "taskkill.exe"
            )
            if candidate.is_file():
                taskkill = str(candidate)
        if taskkill:
            try:
                run_kwargs: dict = {
                    "capture_output": True,
                    "timeout": max(5.0, timeout + 5.0),
                    "check": False,
                }
                if os.name == "nt":
                    run_kwargs["creationflags"] = getattr(
                        subprocess, "CREATE_NO_WINDOW", 0
                    )
                result = subprocess.run(
                    [taskkill, "/PID", str(int(pid)), "/T", "/F"],
                    **run_kwargs,
                )
                if result.returncode == 0:
                    return True
            except (OSError, subprocess.SubprocessError):
                pass
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.DWORD,
        ]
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
            int(pid),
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


def _pid_is_our_daemon(pid: int) -> bool:
    """Check liveness and identity, not just ``kill(pid, 0)``.

    A stale PID file left by a test session made the old code believe a
    tracker was running when the PID had been recycled by an unrelated
    process. ``/proc/<pid>/cmdline`` is authoritative on Linux. On Windows
    ``os.kill(pid, 0)`` terminates the target, so use OpenProcess instead and
    check the live process image.
    """
    if _is_windows():
        image = _windows_process_image(pid)
        if not image:
            return False
        name = image.replace("\\", "/").rsplit("/", 1)[-1].lower()
        if "system-sl" in name:
            return True
        return name in {"python.exe", "pythonw.exe", "python3.exe"}
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False
    cmdline = _read_cmdline(pid)
    if not cmdline:
        return False
    joined = " ".join(cmdline)
    return "--aw-bg" in cmdline or "system-sl" in joined


def is_daemon_running() -> bool:
    if not PID_FILE.exists():
        return False
    try:
        pid = int(PID_FILE.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        PID_FILE.unlink(missing_ok=True)
        return False
    if _pid_is_our_daemon(pid):
        return True
    PID_FILE.unlink(missing_ok=True)
    return False


def _binaries_stamp_path() -> Path:
    return PID_FILE.with_name("aw_daemon_binaries.json")


def write_running_binaries_stamp() -> None:
    """Record which on-disk binaries this supervisor process is running."""
    path = _binaries_stamp_path()
    try:
        payload = {
            "pid": os.getpid(),
            "stamp": aw_binaries.installed_stamp(),
        }
        temp = path.with_name(path.name + ".tmp")
        temp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(temp, path)
    except OSError as exc:
        log.debug("Could not write ActivityWatch binary stamp: %s", exc)


def running_binaries_stamp() -> str | None:
    """Fingerprint of the binaries the running supervisor was started with."""
    path = _binaries_stamp_path()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    stamp = data.get("stamp")
    return stamp if isinstance(stamp, str) and stamp else None


def _acquire_instance_lock():
    """Take a non-blocking exclusive lock for the lifetime of the process."""
    global _lock_handle, _lock_kind
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if _is_windows():
        try:
            import msvcrt
        except ImportError:
            msvcrt = None  # test hosts only; real Windows always has msvcrt
        if msvcrt is not None:
            handle = open(LOCK_FILE, "a+b")
            try:
                handle.seek(0)
                if handle.read(1) == b"":
                    handle.seek(0)
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                handle.close()
                return None
            _lock_handle = handle
            _lock_kind = "msvcrt"
            return handle

    import fcntl

    handle = open(LOCK_FILE, "a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        if exc.errno in (errno.EACCES, errno.EAGAIN):
            return None
        raise
    _lock_handle = handle
    _lock_kind = "fcntl"
    return handle


def _release_instance_lock() -> None:
    global _lock_handle, _lock_kind
    if _lock_handle is not None:
        try:
            if _lock_kind == "msvcrt":
                import msvcrt

                _lock_handle.seek(0)
                msvcrt.locking(_lock_handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(_lock_handle, fcntl.LOCK_UN)
        except Exception:
            pass
        finally:
            _lock_handle.close()
            _lock_handle = None
            _lock_kind = None


# ---------------------------------------------------------------------------
# GNOME Shell extension
# ---------------------------------------------------------------------------

def _gnome_major_version() -> int | None:
    try:
        result = subprocess.run(
            ["gnome-shell", "--version"], capture_output=True, text=True, timeout=3, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    text = (result.stdout or result.stderr).strip()
    match = re.search(r"(\d+)", text)
    return int(match.group(1)) if match else None


def _extension_source_dir() -> Path | None:
    uuid = EXT_UUID
    candidates: list[Path] = []
    appdir = os.environ.get("APPDIR")
    if appdir:
        candidates += [
            Path(appdir) / "usr" / "share" / "gnome-shell-extensions" / uuid,
            Path(appdir)
            / "usr"
            / "share"
            / "system-sl"
            / "activitywatch"
            / "gnome-shell-extensions"
            / uuid,
        ]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates += [
            Path(meipass) / "activitywatch" / "gnome-shell-extensions" / uuid,
            Path(meipass) / "_internal" / "activitywatch" / "gnome-shell-extensions" / uuid,
        ]
    repo = Path(__file__).resolve().parents[3] / "packaging" / "activitywatch" / "gnome-shell-extensions" / uuid
    candidates.append(repo)
    return next((path for path in candidates if (path / "metadata.json").is_file()), None)


def _extension_destination() -> Path:
    return (
        Path.home()
        / ".local"
        / "share"
        / "gnome-shell"
        / "extensions"
        / EXT_UUID
    )


def _extension_enabled() -> bool:
    enabled = subprocess.run(
        ["gnome-extensions", "info", EXT_UUID],
        capture_output=True,
        text=True,
        timeout=3,
        check=False,
    )
    output = f"{enabled.stdout}\n{enabled.stderr}".lower()
    return "state: enabled" in output or "enabled" in output.split("state:", 1)[-1][:40]


def _gnome_dbus_ready() -> bool:
    gdbus = shutil.which("gdbus")
    if not gdbus:
        return False
    try:
        result = subprocess.run(
            [
                gdbus,
                "introspect",
                "--session",
                "--dest",
                "org.gnome.Shell",
                "--object-path",
                DBUS_OBJECT_PATH,
            ],
            capture_output=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def ensure_gnome_wayland_extension() -> str:
    """Install/refresh the Focused Window extension on GNOME Wayland.

    Returns ``not_needed``, ``active``, ``needs_relogin`` or ``missing``.
    The extension is installed from the bundle *and* from the source checkout,
    so a development run behaves exactly like an installed one.
    """
    session = aw_env.detect_session()
    if not (session.is_wayland and session.is_gnome):
        return "not_needed"

    source = _extension_source_dir()
    if source is None:
        log.warning(
            "GNOME Wayland detected, but the Focused Window D-Bus extension "
            "is not bundled. Window titles will be empty."
        )
        return "missing"

    destination = _extension_destination()
    try:
        destination.mkdir(parents=True, exist_ok=True)
        metadata = json.loads((source / "metadata.json").read_text(encoding="utf-8"))
        major = _gnome_major_version()
        versions = list(metadata.get("shell-version", []))
        if major is not None and str(major) not in versions:
            versions.append(str(major))
            metadata["shell-version"] = versions
            metadata["_system_sl_patched"] = True
            log.warning(
                "GNOME %s is newer than the extension's supported range %s; "
                "adding it so window tracking can work.",
                major,
                versions,
            )
        (destination / "metadata.json").write_text(
            json.dumps(metadata, indent=2) + "\n", encoding="utf-8"
        )
        for name in ("extension.js", "prefs.js", "stylesheet.css"):
            src = source / name
            if src.is_file():
                shutil.copy2(src, destination / name)
    except (OSError, json.JSONDecodeError, shutil.Error) as exc:
        log.error("Could not install the GNOME extension: %s", exc)
        return "missing"

    if shutil.which("gnome-extensions"):
        subprocess.run(
            ["gnome-extensions", "enable", EXT_UUID],
            capture_output=True,
            timeout=5,
            check=False,
        )
    else:
        log.warning("gnome-extensions is missing; enable %s manually.", EXT_UUID)

    if _gnome_dbus_ready():
        return "active"
    return "needs_relogin"


# ---------------------------------------------------------------------------
# Enable / disable / start
# ---------------------------------------------------------------------------

def start_aw_background_process() -> None:
    """Start the daemon now, through systemd when the unit is enabled."""
    if is_daemon_running():
        dprint("Daemon already running, returning early")
        return
    if aw_autostart.start_now():
        dprint("ActivityWatch daemon start requested")
        return
    log.error("Could not start the ActivityWatch background process")


def _running_supervisor_is_stale() -> bool:
    """True when the live supervisor predates the binaries currently on disk.

    A newly downloaded install replaces the per-user binaries while the
    existing supervisor keeps running the old process image. Comparing the
    fingerprint recorded at daemon start with the files on disk catches that
    (and an app update that copied a new bundled pair) without restarting a
    supervisor that is already running the current files.
    """
    if not is_daemon_running():
        return False
    recorded = running_binaries_stamp()
    if recorded is None:
        # Older supervisor or one not started by us: only act when a real
        # bundled replacement is waiting, never on a bare manifest mismatch.
        return bool(aw_binaries.stale_binaries())
    return recorded != aw_binaries.installed_stamp()


def enable_activitywatch() -> str:
    """Turn ActivityWatch ON: persist, enable autostart, start immediately."""
    set_aw_user_enabled(True)
    mechanism = aw_autostart.sync(True)
    dprint("Autostart mechanism: %s", mechanism)

    ext_status = ensure_gnome_wayland_extension()
    if _running_supervisor_is_stale() and aw_autostart.restart_now():
        dprint("Restarted ActivityWatch supervisor to pick up updated binaries")
    else:
        start_aw_background_process()

    if mechanism == "manual":
        log.warning(
            "This desktop does not honour XDG autostart or systemd user units. "
            "Add this line to your window manager config: %s",
            aw_env.manual_autostart_hint(),
        )
    return ext_status


def stop_background_process(timeout: float = 5.0) -> bool:
    """Terminate the supervisor via its pid file, if it is one of ours.

    Used by the update path to replace a supervisor that is already running
    with a freshly installed binary, and by :func:`disable_activitywatch`.
    Only a process whose identity still matches ours is signalled, so a
    recycled pid is never killed. Returns True when a live daemon was
    signalled.
    """
    if not PID_FILE.exists():
        return False
    try:
        pid = int(PID_FILE.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        PID_FILE.unlink(missing_ok=True)
        return False
    if not _pid_is_our_daemon(pid):
        PID_FILE.unlink(missing_ok=True)
        return False
    try:
        if _is_windows():
            return _windows_terminate_process(pid, timeout, tree=True)
        os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
    except (OSError, ProcessLookupError):
        pass
    finally:
        PID_FILE.unlink(missing_ok=True)
    return True


def disable_activitywatch() -> None:
    """Turn ActivityWatch OFF and stop every process we started."""
    set_aw_user_enabled(False)
    aw_autostart.disable()
    stop_background_process()


# ---------------------------------------------------------------------------
# Daemon
# ---------------------------------------------------------------------------

class _Child:
    def __init__(self, name: str, args: list[str], env: dict[str, str]):
        self.name = name
        self.args = args
        self.env = env
        self.process: subprocess.Popen | None = None
        self.next_start = 0.0
        self.delay = 5.0
        # A server that was already running when we started is not ours to
        # restart while it keeps answering; the main loop watches it instead.
        self.external = False

    def start(self) -> None:
        kwargs: dict = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "env": self.env,
        }
        if _is_windows():
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            kwargs["start_new_session"] = True
        self.process = subprocess.Popen(self.args, **kwargs)
        log.info("Started %s (pid %s)", self.name, self.process.pid)
        self.next_start = 0.0

    def running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def stop(self, timeout: float = 5.0) -> None:
        if self.process is None or self.process.poll() is not None:
            return
        self.process.terminate()
        try:
            self.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=timeout)

    def supervise(self, now: float) -> None:
        """Restart a dead child with exponential backoff."""
        if self.external:
            return
        if self.process is None:
            if now >= self.next_start:
                self.start()
            return
        if self.process.poll() is None:
            return
        log.warning(
            "%s exited with code %s; restarting in %.0fs",
            self.name,
            self.process.returncode,
            self.delay,
        )
        self.next_start = now + self.delay
        self.delay = min(self.delay * 2, MAX_RESTART_DELAY)
        self.process = None


def _child_environment(session: aw_env.SessionInfo) -> dict[str, str]:
    env = dict(os.environ)
    env.update(aw_env.session_environment(session))
    # Keep the systemd unit's stdout out of the user's terminal/journal noise.
    env.setdefault("RUST_LOG", "info")
    return env


def run_activitywatch_daemon(port: int | None = None) -> int:
    """Entrypoint for ``system-sl --aw-bg``. Returns an exit code."""
    dprint("=== run_activitywatch_daemon starting ===")

    if not (sys.platform.startswith("linux") or _is_windows()):
        log.info("ActivityWatch tracking is only available on Linux and Windows; exiting.")
        return 0
    if not is_aw_user_enabled():
        log.info("ActivityWatch disabled by user, exiting")
        return 0

    if _acquire_instance_lock() is None:
        log.info("Another ActivityWatch daemon already holds the lock; exiting")
        return 0

    # New files (raw database, WAL, derived index) are private to the user.
    # The umask applies to every child started below.
    previous_umask = os.umask(0o077) if hasattr(os, "umask") else None

    try:
        status = aw_env.support_status()
        if not status.supported:
            log.warning("ActivityWatch cannot run here: %s", status.reason)
            return 0

        session = aw_env.wait_for_session(timeout=180)
        if not session.has_graphics:
            log.warning(
                "No Wayland/X11 session appeared after 180s; not starting the "
                "watcher. It will start at the next login."
            )
            return 0
        os.environ.update(aw_env.session_environment(session))

        config = runtime_config()
        harden_permissions()
        port = int(port or config["port"])
        database = Path(config["db_path"])
        idle_timeout = int(config["idle_timeout"])

        ext_status = ensure_gnome_wayland_extension()
        if ext_status == "needs_relogin":
            log.warning(
                "GNOME extension installed; log out and back in once to enable "
                "window title tracking."
            )

        windows = _is_windows()
        binaries = aw_binaries.ensure_binaries()
        server_bin = binaries.get(aw_binaries.server_binary_name())
        if windows:
            window_bin = binaries.get(aw_binaries.window_watcher_binary_name())
            afk_bin = binaries.get(aw_binaries.afk_watcher_binary_name())
            watcher_bin = None
            if server_bin is None or window_bin is None or afk_bin is None:
                log.error("ActivityWatch binaries are unavailable; not starting.")
                return 1
        else:
            watcher_bin = binaries.get(aw_binaries.window_watcher_binary_name())
            window_bin = afk_bin = None
            if server_bin is None or watcher_bin is None:
                log.error("ActivityWatch binaries are unavailable; not starting.")
                return 1

        if upstream_activitywatch_running():
            log.info(
                "Upstream ActivityWatch is also running on port 5600; both "
                "trackers will record separately."
            )

        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
        write_running_binaries_stamp()
        child_env = _child_environment(session)

        children: list[_Child] = []
        stopping = False

        def shutdown(reason: str = "") -> None:
            nonlocal stopping
            if stopping:
                return
            stopping = True
            if reason:
                log.info("Stopping ActivityWatch: %s", reason)
            for child in reversed(children):
                child.stop()
            PID_FILE.unlink(missing_ok=True)
            _release_instance_lock()

        def handle_signal(_signum, _frame) -> None:
            shutdown("signal")
            raise SystemExit(0)

        signal.signal(signal.SIGTERM, handle_signal)
        signal.signal(signal.SIGINT, handle_signal)

        server = _Child(
            "aw-server-rust",
            [str(server_bin), "--host", "127.0.0.1", "--port", str(port), "--dbpath", str(database)],
            child_env,
        )
        children.append(server)

        if is_aw_server_alive(port):
            log.info("ActivityWatch server already answers on port %s", port)
            server.external = True
        else:
            server.start()
            deadline = time.monotonic() + SERVER_START_TIMEOUT
            while time.monotonic() < deadline and not is_aw_server_alive(port):
                if server.process is not None and server.process.poll() is not None:
                    break
                time.sleep(0.25)
            if not is_aw_server_alive(port):
                log.error(
                    "aw-server-rust did not answer on port %s within %.0fs",
                    port,
                    SERVER_START_TIMEOUT,
                )
                shutdown("server failed to start")
                return 1

        if windows:
            aw_env.prepare_watcher_runtime_dirs()
            window_watcher = _Child(
                "aw-watcher-window",
                [
                    str(window_bin),
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                ],
                child_env,
            )
            afk_watcher = _Child(
                "aw-watcher-afk",
                [
                    str(afk_bin),
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--timeout",
                    str(idle_timeout),
                ],
                child_env,
            )
            children.extend([window_watcher, afk_watcher])
            window_watcher.start()
            afk_watcher.start()
        else:
            watcher = _Child(
                "aw-awatcher",
                [
                    str(watcher_bin),
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--idle-timeout",
                    str(idle_timeout),
                ],
                child_env,
            )
            children.append(watcher)
            watcher.start()

            # wlroots only reports the focused toplevel when focus *changes*.
            # Re-focus the current window once so a tracker started after login
            # (or after the user switches it on) records the window immediately.
            time.sleep(1.5)
            aw_env.nudge_focused_window(session)

        log.info(
            "ActivityWatch is running (port %s, db %s, idle %ss)",
            port,
            database,
            idle_timeout,
        )

        while not stopping:
            time.sleep(5)
            if not is_aw_user_enabled():
                shutdown("disabled by user")
                break
            now = time.monotonic()
            if server.external and not is_aw_server_alive(port):
                log.warning(
                    "The external ActivityWatch server on port %s stopped; "
                    "starting a supervised copy",
                    port,
                )
                server.external = False
                server.process = None
                server.next_start = now
            for child in children:
                child.supervise(now)
        return 0
    finally:
        if previous_umask is not None:
            os.umask(previous_umask)
        if PID_FILE.exists():
            try:
                if int(PID_FILE.read_text(encoding="utf-8").strip()) == os.getpid():
                    PID_FILE.unlink(missing_ok=True)
            except (OSError, ValueError):
                PID_FILE.unlink(missing_ok=True)
        _release_instance_lock()


def activitywatch_status() -> dict:
    """A read-only snapshot used by the GUI and ``--check-activitywatch``."""
    config = _read_settings()
    session = aw_env.detect_session()
    return {
        "supported": aw_env.support_status().supported,
        "enabled": is_aw_user_enabled(),
        "daemon_running": is_daemon_running(),
        "server_alive": is_aw_server_alive(config.get("port")),
        "port": config.get("port"),
        "db_path": config.get("db_path"),
        "autostart": aw_autostart.mechanism(session),
        "session": session,
        "upstream_activitywatch": upstream_activitywatch_running(),
    }
