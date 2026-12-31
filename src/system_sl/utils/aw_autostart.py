r"""Start ActivityWatch at login on every supported Linux desktop and Windows.

On Windows the supervisor is registered in the per-user Registry ``Run`` key
(``HKCU\Software\Microsoft\Windows\CurrentVersion\Run\SL-ActivityWatch``).

On Linux, XDG autostart works on GNOME, Plasma, XFCE and friends.  It does not
work on sway, Hyprland, river, Wayfire or any other bare wlroots compositor,
because those sessions do not implement the XDG autostart specification.
Editing each user's window-manager config is not an option for an installer.

A systemd *user* unit at ``default.target`` is the one trigger every Linux
desktop on a systemd distribution honours, so it is the primary mechanism.
``graphical-session.target`` is intentionally not used: it is inactive on a
normal sway session.  The daemon itself waits for the compositor socket and
discovers its environment, so starting before the desktop is ready is safe.

The ``systemctl`` binary is a convenience here.  The unit and the
``default.target.wants`` symlink are written directly; ``systemctl`` is only
used to refresh an already-loaded unit and to start/stop it immediately.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from system_sl.services.aw_env import detect_session, systemd_user_available
from system_sl.utils.autostart import CrossPlatformAutostart

log = logging.getLogger(__name__)

UNIT_NAME = "sl-activitywatch.service"
XDG_APP_NAME = "SL-ActivityWatch"
WINDOWS_STARTUP_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
SYSTEMD_CONFIG_HOME = Path(".config")


def _is_windows() -> bool:
    return sys.platform.startswith("win") or os.name == "nt"


def _windows_autostart() -> CrossPlatformAutostart:
    entry = CrossPlatformAutostart(XDG_APP_NAME, ["--aw-bg"])
    if getattr(entry, "os_type", None) != "Windows":
        entry.os_type = "Windows"
    # Keep the registry Run value in lockstep with command_args(), the same
    # vector Linux unit and XDG entries use.
    entry._get_exec_args = command_args
    return entry


def windows_entry_description() -> str:
    return f"HKCU\\{WINDOWS_STARTUP_KEY}\\{XDG_APP_NAME}"


def config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def unit_path() -> Path:
    return config_home() / "systemd" / "user" / UNIT_NAME


def wants_dir() -> Path:
    return config_home() / "systemd" / "user" / "default.target.wants"


def wants_link() -> Path:
    return wants_dir() / UNIT_NAME


def xdg_entry_path() -> Path:
    return config_home() / "autostart" / "sl-activitywatch.desktop"


def _systemctl(*args: str, timeout: float = 10.0) -> subprocess.CompletedProcess | None:
    binary = shutil.which("systemctl")
    if not binary:
        return None
    try:
        return subprocess.run(
            [binary, "--user", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("systemctl --user %s failed: %s", " ".join(args), exc)
        return None


def daemon_reload() -> None:
    _systemctl("daemon-reload")


def command_args() -> list[str]:
    """The exact argument vector that starts the background daemon."""
    return CrossPlatformAutostart(XDG_APP_NAME, ["--aw-bg"]).command_args()


_SIMPLE_SYSTEMD_ARG = re.compile(r"^[A-Za-z0-9_@+=:,./-]+$")


def quote_systemd_arg(arg: str) -> str:
    """Quote one ExecStart argument for systemd's parser.

    systemd does not understand shell single quotes, and ``$`` and ``%`` are
    expanded even inside double quotes (``%`` starts a specifier), so both
    are doubled.
    """
    if _SIMPLE_SYSTEMD_ARG.fullmatch(arg) and "%" not in arg and "$" not in arg:
        return arg
    escaped = (
        arg.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("%", "%%")
        .replace("$", "$$")
    )
    return f'"{escaped}"'


def unit_content(args: list[str] | None = None) -> str:
    exec_start = " ".join(quote_systemd_arg(part) for part in (args or command_args()))
    return (
        "[Unit]\n"
        "Description=THE SYSTEM ActivityWatch background tracker\n"
        "Documentation=https://github.com/sproutcake23/System-SL\n"
        "StartLimitIntervalSec=120\n"
        "StartLimitBurst=5\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={exec_start}\n"
        "Restart=on-failure\n"
        "RestartSec=10\n"
        "TimeoutStopSec=15\n"
        "KillMode=control-group\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def _remove_xdg_entry() -> None:
    try:
        xdg_entry_path().unlink(missing_ok=True)
    except OSError as exc:
        log.debug("Could not remove %s: %s", xdg_entry_path(), exc)


def write_unit(args: list[str] | None = None) -> bool:
    """Write the unit when its contents changed. Returns True if it changed."""
    path = unit_path()
    content = unit_content(args)
    try:
        if path.is_file() and path.read_text(encoding="utf-8") == content:
            return False
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return True


def enable_unit() -> bool:
    """Write and enable the unit without requiring ``systemctl enable``."""
    try:
        write_unit()
        wants_dir().mkdir(parents=True, exist_ok=True)
        link = wants_link()
        target = unit_path()
        if link.is_symlink() and os.readlink(link) == str(target):
            pass
        else:
            link.unlink(missing_ok=True)
            link.symlink_to(target)
    except OSError as exc:
        log.error("Could not enable %s: %s", UNIT_NAME, exc)
        return False
    # Always reload: the unit may already be loaded from an older file whose
    # ExecStart pointed at a deleted AppImage.
    daemon_reload()
    return True


def is_enabled() -> bool:
    """True when the login mechanism will start the tracker."""
    if _is_windows():
        try:
            return bool(_windows_autostart().is_enabled())
        except Exception as exc:
            log.debug("Could not read the Windows startup entry: %s", exc)
            return False
    if unit_path().is_file() and wants_link().is_symlink():
        return True
    return xdg_entry_path().is_file()


def is_active() -> bool:
    if _is_windows():
        from system_sl.services.aw_daemon import is_daemon_running

        return bool(is_daemon_running())
    result = _systemctl("is-active", "--quiet", UNIT_NAME, timeout=3)
    return bool(result is not None and result.returncode == 0)


def start_now() -> bool:
    """Start the tracker immediately through the unit, or by spawning it."""
    if _is_windows():
        return _spawn_daemon()
    if unit_path().is_file() and wants_link().is_symlink():
        result = _systemctl("start", "--no-block", UNIT_NAME)
        if result is not None and result.returncode == 0:
            return True
    return _spawn_daemon()


def stop_now() -> bool:
    if _is_windows():
        from system_sl.services.aw_daemon import stop_background_process

        return bool(stop_background_process())
    if unit_path().is_file():
        result = _systemctl("stop", UNIT_NAME)
        if result is not None and result.returncode == 0:
            return True
    return False


def _spawn_daemon() -> bool:
    args = command_args()
    kwargs: dict = {}
    if _is_windows():
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **kwargs,
        )
        return True
    except OSError as exc:
        log.error("Could not start %s: %s", args[0], exc)
        return False


def disable() -> None:
    """Remove both autostart mechanisms and stop the running unit."""
    if _is_windows():
        try:
            _windows_autostart().disable()
        except Exception as exc:
            log.debug("Could not remove the Windows startup entry: %s", exc)
        return
    _systemctl("disable", "--now", UNIT_NAME)
    try:
        wants_link().unlink(missing_ok=True)
        unit_path().unlink(missing_ok=True)
    except OSError as exc:
        log.debug("Could not remove the ActivityWatch unit: %s", exc)
    _remove_xdg_entry()
    daemon_reload()


def _xdg_desktop_supported(session=None) -> bool:
    session = session or detect_session()
    desktop = session.desktop.lower()
    return any(
        name in desktop
        for name in (
            "gnome",
            "kde",
            "plasma",
            "xfce",
            "cinnamon",
            "mate",
            "lxqt",
            "lxde",
            "budgie",
            "pantheon",
        )
    )


def sync(enabled: bool) -> str:
    """Make the autostart mechanism match ``enabled``.

    Returns the mechanism in use: ``systemd-user``, ``xdg-autostart``,
    ``manual``, ``disabled`` or ``unsupported``.
    """
    if _is_windows():
        if not enabled:
            disable()
            return "disabled"
        try:
            if _windows_autostart().ensure_synced():
                return "registry-startup"
        except Exception as exc:
            log.debug("Could not write the Windows startup entry: %s", exc)
        return "unsupported"
    if not sys.platform.startswith("linux"):
        return "unsupported"
    if not enabled:
        disable()
        return "disabled"

    if systemd_user_available():
        # One trigger only: a leftover XDG entry would start a second daemon
        # at login on GNOME/Plasma. The daemon's flock would hide the race,
        # but two launchers make failures much harder to diagnose.
        _remove_xdg_entry()
        if enable_unit():
            return "systemd-user"
        # Fall through to XDG when the unit could not be written.

    session = detect_session()
    if _xdg_desktop_supported(session):
        autostart = CrossPlatformAutostart(XDG_APP_NAME, ["--aw-bg"])
        autostart.ensure_synced()
        return "xdg-autostart"
    return "manual"


def repair_paths() -> bool:
    """Rewrite paths after an AppImage rename, update or install move.

    Returns True when a unit or desktop entry actually changed, so the caller
    can restart a running supervisor that still points at the old executable.
    """
    changed = False
    if _is_windows():
        try:
            autostart = _windows_autostart()
            if not autostart.is_enabled():
                return False
            before = autostart.recorded_args()
            ok = autostart.ensure_synced()
            after = autostart.recorded_args()
            return bool(ok and after != before)
        except Exception as exc:
            log.debug("Could not repair the Windows startup entry: %s", exc)
            return False
    if not sys.platform.startswith("linux"):
        return False
    if unit_path().is_file():
        if write_unit():
            changed = True
            daemon_reload()
    if xdg_entry_path().is_file():
        autostart = CrossPlatformAutostart(XDG_APP_NAME, ["--aw-bg"])
        before = autostart.recorded_args()
        autostart.ensure_synced()
        if autostart.recorded_args() != before:
            changed = True
    return changed


def restart_now() -> bool:
    """Restart the tracker so a freshly installed binary is used.

    The systemd unit, when enabled, is restarted so systemd launches the new
    executable. Desktops without systemd stop the pid-tracked daemon and spawn
    a new one.
    """
    if _is_windows():
        from system_sl.services.aw_daemon import stop_background_process

        stop_background_process()
        return _spawn_daemon()
    if unit_path().is_file() and wants_link().is_symlink():
        result = _systemctl("restart", "--no-block", UNIT_NAME)
        if result is not None and result.returncode == 0:
            return True
    from system_sl.services.aw_daemon import stop_background_process

    stop_background_process()
    return _spawn_daemon()


def mechanism(session=None) -> str:
    """Describe which mechanism will be used after the next login."""
    if _is_windows():
        return "registry-startup" if is_enabled() else "registry-startup (not enabled)"
    if not sys.platform.startswith("linux"):
        return "unsupported"
    if unit_path().is_file() and wants_link().is_symlink():
        return "systemd-user"
    if xdg_entry_path().is_file():
        return "xdg-autostart"
    if systemd_user_available():
        return "systemd-user (not enabled)"
    if _xdg_desktop_supported(session):
        return "xdg-autostart (not enabled)"
    return "manual"
