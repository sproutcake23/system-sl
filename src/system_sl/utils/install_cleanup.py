"""Remove what earlier versions left behind and repoint stale entries.

Runs on every launch, after any staged update has been applied. Each step is
best-effort: a cleanup that fails must never stop the app from starting.
"""

import os
import shlex
import sys
from pathlib import Path

from system_sl.utils.autostart import CrossPlatformAutostart


def cleanup_previous_installs() -> None:
    for step in (
        _remove_old_appimages,
        _remove_stranded_update_files,
        _remove_stray_windows_copy,
        _remove_old_windows_shortcut,
        _repair_autostart,
        _repair_activitywatch_autostart,
    ):
        try:
            step()
        except Exception as e:
            print(f"[cleanup] {step.__name__} failed: {e}")


def _remove_old_appimages() -> None:
    """Delete older release AppImages and repoint a menu entry left dangling.

    Installing a new version by hand (download, run) left the old AppImage in
    place, and the menu entry kept launching it.
    """
    from system_sl.utils.appimage_install import APPLICATIONS_DIR, DESKTOP_FILE, write_desktop_entry
    from system_sl.utils.auto_updater import appimage_version, running_appimage

    current = running_appimage()
    if current is None:
        return
    current_version = appimage_version(current.name)
    if current_version is None:
        # Renamed by the user, so there is no telling which copies are older.
        return

    for folder in {current.parent, APPLICATIONS_DIR}:
        if not folder.is_dir():
            continue
        for path in folder.glob("system-sl-*-x86_64.AppImage"):
            version = appimage_version(path.name)
            if version is not None and version < current_version:
                path.unlink(missing_ok=True)
                print(f"[cleanup] Removed old version {path}")

    if DESKTOP_FILE.is_file():
        target = _desktop_entry_executable(DESKTOP_FILE)
        if target is None or not target.is_file():
            write_desktop_entry(current)


def _remove_stranded_update_files() -> None:
    """Delete update leftovers that nothing will ever use again."""
    from system_sl.utils.auto_updater import _load_pending_update, running_appimage

    # A staged AppImage that is not recorded as pending will never be applied.
    appimage = running_appimage()
    if appimage is not None:
        staged = appimage.with_name(appimage.name + ".new")
        if staged.is_file() and _load_pending_update()[0] is None:
            staged.unlink()

    # Windows renames the running .exe aside during an update.
    if os.name == "nt" and getattr(sys, "frozen", False):
        exe = Path(sys.executable).resolve()
        exe.with_name(exe.name + ".old").unlink(missing_ok=True)


def _remove_stray_windows_copy() -> None:
    """Delete the copy that older updaters installed into %APPDATA%.

    The installer puts the app in %LOCALAPPDATA%, but updates up to 1.4.5
    went to %APPDATA%\\system-sl (the data folder) and pointed the desktop
    shortcut there, leaving two copies of the app.
    """
    if os.name != "nt" or not getattr(sys, "frozen", False):
        return
    stray = Path(os.environ["APPDATA"]) / "system-sl" / "system-sl.exe"
    running = Path(sys.executable).resolve()
    if not stray.is_file() or stray.resolve() == running:
        return

    stray.unlink()
    stray.with_name(stray.name + ".old").unlink(missing_ok=True)
    print(f"[cleanup] Removed stray copy {stray}")

    from system_sl.utils.auto_updater import write_windows_shortcut
    shortcut = Path(os.environ["USERPROFILE"]) / "Desktop" / "Arise.lnk"
    if shortcut.is_file():
        write_windows_shortcut(shortcut, running)


def _remove_old_windows_shortcut() -> None:
    """Delete the pre-rebrand desktop shortcut left behind by upgrading users."""
    if os.name != "nt":
        return
    old = Path(os.environ["USERPROFILE"]) / "Desktop" / "THE SYSTEM.lnk"
    if old.is_file():
        old.unlink()
        print(f"[cleanup] Removed old shortcut {old}")


def _repair_autostart() -> None:
    """Point the autostart entry at this copy if it launches nothing useful.

    The entry used to keep launching a deleted or older copy after a manual
    install or an AppImage rename, so the notifier silently stopped or ran
    the old version. Compare the whole recorded command (not just a version
    number parsed from the filename) against what this copy should write:
    renamed AppImages and moved installations often have no parseable version.
    """
    autostart = CrossPlatformAutostart("SL-Notifier")
    if not autostart.is_enabled():
        return

    desired = autostart.command_args()
    recorded_args = autostart.recorded_args()
    recorded = autostart.recorded_executable()
    if recorded_args == desired and recorded is not None and recorded.is_file():
        return

    autostart.enable()
    print("[cleanup] Repointed autostart at this copy")


def _repair_activitywatch_autostart() -> None:
    """Keep ActivityWatch on this copy *and* running the current tracker binary.

    The update and install paths rename or delete AppImages, which leaves a
    unit whose ExecStart points at a file that no longer exists. It used to be
    repaired only for the notifier, so a renamed AppImage silently stopped
    tracking at the next login. A supervisor that is already running also
    keeps the old process image, so an updated ``aw-server-rust`` (now carrying
    the web UI) would not take effect until the next login; restart it here.
    """
    import sys

    windows = sys.platform.startswith("win") or os.name == "nt"
    if not sys.platform.startswith("linux") and not windows:
        return
    from system_sl.services.aw_binaries import installed_stamp, stale_binaries
    from system_sl.services.aw_daemon import (
        is_aw_user_enabled,
        is_daemon_running,
        running_binaries_stamp,
    )
    from system_sl.services.aw_provider import MODE_MANAGED, resolve_mode

    # External/off installs are not ours to repair or restart.
    if resolve_mode() != MODE_MANAGED:
        return
    from system_sl.utils.aw_autostart import (
        is_active,
        is_enabled,
        repair_paths,
        restart_now,
        unit_path,
        xdg_entry_path,
    )

    if not is_aw_user_enabled():
        return
    if windows:
        if not is_enabled():
            return
    elif not unit_path().is_file() and not xdg_entry_path().is_file():
        return

    paths_changed = repair_paths()
    running = is_daemon_running() or is_active()
    binaries_changed = False
    if running:
        recorded = running_binaries_stamp()
        if recorded is None:
            # A supervisor started before stamp tracking (or one not started
            # by us): only restart it when a real bundled replacement is
            # waiting, otherwise a permanently mismatched installed copy would
            # restart the tracker on every launch.
            binaries_changed = bool(stale_binaries())
        else:
            # Restart only when the files on disk actually changed since the
            # supervisor started. A manifest re-pin with no new binaries leaves
            # the installed copy's stamp unchanged and needs no restart.
            binaries_changed = recorded != installed_stamp()
    if running and (paths_changed or binaries_changed):
        if restart_now():
            print("[cleanup] Restarted ActivityWatch to use the updated tracker")


def _desktop_entry_executable(desktop_file: Path) -> Path | None:
    for line in desktop_file.read_text().splitlines():
        if line.startswith("Exec="):
            try:
                parts = shlex.split(line[len("Exec="):])
            except ValueError:
                return None
            return Path(parts[0]) if parts else None
    return None
