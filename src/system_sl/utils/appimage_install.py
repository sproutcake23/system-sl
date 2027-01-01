"""Install the running AppImage: move it to ~/Applications, add a menu entry
and an icon, and keep both pointing at the file when it moves or is renamed.
"""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from system_sl.utils.autostart import CrossPlatformAutostart
from system_sl.utils.host_env import host_env

APPLICATIONS_DIR = Path.home() / "Applications"
DESKTOP_FILE = Path.home() / ".local" / "share" / "applications" / "system-sl.desktop"


def user_icon_file() -> Path:
    """Location of the per-user hicolor app icon."""
    return (
        Path.home()
        / ".local"
        / "share"
        / "icons"
        / "hicolor"
        / "scalable"
        / "apps"
        / "system-sl.svg"
    )


ICON_FILE = user_icon_file()


def _quote_exec_arg(arg: str) -> str:
    """Quote one Exec argument as the desktop entry spec requires.

    Inside quotes, ", `, $ and \\ are escaped with a backslash. Exec is also
    a string value, so every backslash is then escaped again, and a literal
    % must be written as %% because it starts a field code.
    """
    escaped = re.sub(r'(["`$\\])', r"\\\1", arg)
    return '"' + escaped.replace("\\", "\\\\").replace("%", "%%") + '"'


def _find_bundled_icon() -> Path | None:
    if os.environ.get("APPDIR"):
        appdir_icon = Path(os.environ["APPDIR"]) / "system-sl.svg"
        if appdir_icon.is_file():
            return appdir_icon
    from system_sl.utils.paths import get_asset_path

    icon = get_asset_path("system-sl.svg")
    return icon if icon.is_file() else None


def install_icon(destination: Path | None = None) -> bool:
    """Copy the bundled app icon into the user's hicolor theme."""
    icon = _find_bundled_icon()
    if icon is None:
        return False
    target = destination or user_icon_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(icon, target)
    return True


def _refresh_kde_menu_cache() -> None:
    """Refresh KDE's application menu cache if running on KDE Plasma."""
    # Detect KDE Plasma
    xdg_current_desktop = os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
    kde_session_version = os.environ.get("KDE_SESSION_VERSION", "")

    is_kde = (
        "kde" in xdg_current_desktop
        or kde_session_version in ("5", "6")
    )

    if not is_kde:
        return

    # Try kbuildsycoca6 first (KDE Plasma 6), then kbuildsycoca5 (Plasma 5)
    for cmd in ("kbuildsycoca6", "kbuildsycoca5"):
        try:
            # Run in background, don't wait for it. kbuildsycoca is a Qt
            # program, so it must not see our bundled Qt (see host_env).
            subprocess.Popen(
                [cmd],
                env=host_env(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            break
        except FileNotFoundError:
            continue


def write_desktop_entry(appimage: Path) -> None:
    """Write the menu entry that launches ``appimage``."""
    icon = "system-sl" if user_icon_file().is_file() else "utilities-terminal"
    DESKTOP_FILE.parent.mkdir(parents=True, exist_ok=True)
    DESKTOP_FILE.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=THE SYSTEM\n"
        f"Exec={_quote_exec_arg(str(appimage))}\n"
        "Terminal=false\n"
        f"Icon={icon}\n"
        "Categories=Utility;\n"
        "Comment=Arise, Player.\n"
        "StartupNotify=true\n"
    )
    _refresh_kde_menu_cache()


def appimage_moved(new_path: Path, *, create_entry: bool = False) -> None:
    """Point this process, the menu entry and autostart at ``new_path``."""
    os.environ["APPIMAGE"] = str(new_path)
    if create_entry or DESKTOP_FILE.is_file():
        write_desktop_entry(new_path)
    autostart = CrossPlatformAutostart("SL-Notifier")
    if autostart.is_enabled():
        autostart.enable()
    if sys.platform.startswith("linux"):
        # Only a managed install has autostart entries of ours to repair; an
        # external ActivityWatch is the user's own setup, hands off.
        from system_sl.services.aw_provider import MODE_MANAGED, resolve_mode

        if resolve_mode() == MODE_MANAGED:
            from system_sl.utils.aw_autostart import repair_paths

            repair_paths()


def install_appimage(appimage: Path) -> Path:
    """Move ``appimage`` into ~/Applications and add a menu entry and icon.

    Moving is safe while it runs: the mounted image keeps its open inode.
    Returns the installed path.
    """
    target = APPLICATIONS_DIR / appimage.name
    if appimage.resolve() != target.resolve():
        APPLICATIONS_DIR.mkdir(parents=True, exist_ok=True)
        shutil.move(appimage, target)
    os.chmod(target, 0o755)
    install_icon()
    appimage_moved(target, create_entry=True)
    return target
