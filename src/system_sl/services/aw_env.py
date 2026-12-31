"""Detect the desktop environment ActivityWatch has to run in.

On Linux the ActivityWatch daemon can be started by a systemd user unit before
the compositor exists, and a user's systemd manager usually does not have
``WAYLAND_DISPLAY``/``DISPLAY``/``XDG_CURRENT_DESKTOP`` in its environment.
This module does the discovery: it reads the process environment when it is
available, falls back to logind, and finally reads the compositor's own
``/proc/<pid>/environ``.  On Windows the official watchers use Win32 APIs, so
the graphical session check is satisfied by the desktop platform itself.
Nothing here imports Qt or starts a process that would outlive the call.
"""

from __future__ import annotations

import os
import json
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

# The binaries are static musl builds, so the host libc does not matter for
# them. Kept around for the health report, where an old glibc still explains a
# broken PyInstaller/AppImage runtime.
MIN_GLIBC = (2, 17)

_ARCH_ALIASES = {
    "x86_64": "x86_64",
    "amd64": "x86_64",
    "aarch64": "aarch64",
    "arm64": "aarch64",
}

# Process names of the compositors/desktop shells we know about. The first
# match wins; Wayland shells are preferred because that is what the watcher
# queries first.
_COMPOSITORS = {
    "gnome-shell": "gnome",
    "mutter": "gnome",
    "kwin_wayland": "kde",
    "kwin_x11": "kde",
    "plasmashell": "kde",
    "sway": "sway",
    "hyprland": "hyprland",
    "river": "river",
    "wayfire": "wayfire",
    "labwc": "labwc",
    "niri": "niri",
    "cosmic-comp": "cosmic",
    "weston": "weston",
    "cinnamon": "cinnamon",
    "xfwm4": "xfce",
    "marco": "mate",
    "openbox": "openbox",
    "i3": "i3",
}

_XDG_AUTOSTART_DESKTOPS = (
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

_SESSION_ENV_KEYS = (
    "WAYLAND_DISPLAY",
    "DISPLAY",
    "XDG_RUNTIME_DIR",
    "XDG_SESSION_TYPE",
    "XDG_CURRENT_DESKTOP",
    "XDG_SESSION_DESKTOP",
    "DESKTOP_SESSION",
    "DBUS_SESSION_BUS_ADDRESS",
    "XAUTHORITY",
    "SWAYSOCK",
    "I3SOCK",
    "HYPRLAND_INSTANCE_SIGNATURE",
)


@dataclass(frozen=True)
class SessionInfo:
    """What we could learn about the current graphical session."""

    session_type: str = ""
    desktop: str = ""
    compositor: str = ""
    wayland_display: str = ""
    display: str = ""
    dbus_address: str = ""
    runtime_dir: str = ""
    xauthority: str = ""
    sway_socket: str = ""
    hyprland_signature: str = ""
    source: str = ""

    @property
    def is_wayland(self) -> bool:
        return self.session_type == "wayland" or bool(self.wayland_display)

    @property
    def is_x11(self) -> bool:
        return self.session_type == "x11" or bool(self.display)

    @property
    def is_windows(self) -> bool:
        return self.session_type == "windows" or self.compositor == "windows"

    @property
    def has_graphics(self) -> bool:
        return self.is_wayland or self.is_x11 or self.is_windows

    @property
    def is_gnome(self) -> bool:
        return "gnome" in f"{self.desktop} {self.compositor}".lower()

    @property
    def is_kde(self) -> bool:
        return any(
            token in f"{self.desktop} {self.compositor}".lower()
            for token in ("kde", "plasma", "kwin")
        )

    @property
    def is_wlroots(self) -> bool:
        return self.compositor.lower() in {
            "sway",
            "hyprland",
            "river",
            "wayfire",
            "labwc",
            "niri",
        }


@dataclass(frozen=True)
class SupportStatus:
    """Whether ActivityWatch can run here, and why not when it cannot."""

    supported: bool
    reason: str
    arch: str
    libc: str
    systemd: bool
    session: SessionInfo = field(default_factory=SessionInfo)
    details: dict = field(default_factory=dict)


def is_windows() -> bool:
    return sys.platform.startswith("win") or os.name == "nt"


def windows_watcher_queue_dir() -> Path:
    """The shared aw-client queue directory of the official Windows watchers."""
    base = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
    return (
        Path(base) / "activitywatch" / "activitywatch" / "aw-client" / "queued"
    )


def prepare_watcher_runtime_dirs() -> None:
    """Pre-create the directory the two Windows watchers race to create.

    aw-client's RequestQueue does a non-atomic ``exists()`` then ``makedirs()``
    for its queue directory. The window and AFK watchers start together, so
    one can lose that race with FileExistsError and exit. Creating the shared
    directory first removes the race; failures are left to the watcher itself.
    """
    if not is_windows():
        return
    try:
        windows_watcher_queue_dir().mkdir(parents=True, exist_ok=True)
    except OSError:
        pass


def is_linux() -> bool:
    return sys.platform.startswith("linux")


def is_supported_platform() -> bool:
    return is_linux() or is_windows()


def arch_key() -> str | None:
    """Return the canonical architecture key, or None when unsupported."""
    return _ARCH_ALIASES.get(platform.machine().lower())


def glibc_version() -> tuple[int, ...] | None:
    """Return the host glibc version, or None on musl/non-glibc systems."""
    try:
        value = os.confstr("CS_GNU_LIBC_VERSION")  # type: ignore[attr-defined]
    except (AttributeError, OSError, ValueError):
        return None
    if not value:
        return None
    match = re.search(r"(\d+(?:\.\d+)*)", value)
    return tuple(int(part) for part in match.group(1).split(".")) if match else None


def libc_description() -> str:
    if is_windows():
        return "Windows"
    version = glibc_version()
    if version is not None:
        return "glibc " + ".".join(map(str, version))
    return "musl or unknown libc"


def systemd_user_available() -> bool:
    """True when this login has a working systemd user manager.

    Older systems and non-systemd distributions (Void, Alpine, Artix) fail
    the runtime-directory check. The ``systemctl`` probe is a fallback for
    containers and unusual setups where the private socket lives elsewhere.
    """
    if is_windows() or not Path("/run/systemd/system").is_dir():
        return False
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir and (Path(runtime_dir) / "systemd" / "private").exists():
        return True
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return False
    try:
        result = subprocess.run(
            [systemctl, "--user", "show-environment"],
            capture_output=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _norm(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def _desktop_tokens(*values: str) -> str:
    tokens: list[str] = []
    for value in values:
        for part in re.split(r"[:;]", value or ""):
            part = part.strip()
            if part and part.lower() not in (token.lower() for token in tokens):
                tokens.append(part)
    return ":".join(tokens)


def _read_proc_environ(pid: int) -> dict[str, str]:
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return {}
    result: dict[str, str] = {}
    for item in raw.split(b"\0"):
        if b"=" not in item:
            continue
        key, _, value = item.partition(b"=")
        try:
            key_text = key.decode("utf-8")
            value_text = value.decode("utf-8", "replace")
        except UnicodeDecodeError:
            continue
        if key_text in _SESSION_ENV_KEYS:
            result[key_text] = value_text
    return result


def _same_uid_processes() -> list[tuple[int, str, dict[str, str]]]:
    """Return ``(pid, comm, session_env)`` for this user's processes."""
    if not hasattr(os, "getuid") or not Path("/proc").is_dir():
        return []
    uid = os.getuid()
    result: list[tuple[int, str, dict[str, str]]] = []
    proc = Path("/proc")
    try:
        entries = list(proc.iterdir())
    except OSError:
        return result
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid != uid:
                continue
            comm = (entry / "comm").read_text().strip()
        except OSError:
            continue
        result.append((int(entry.name), comm, _read_proc_environ(int(entry.name))))
    return result


def _compositor_from_processes() -> tuple[str, dict[str, str]]:
    """Find the first known compositor process owned by this user."""
    processes = _same_uid_processes()
    # Prefer Wayland shells/compositors over helper processes such as
    # plasmashell or Xwayland, which can appear without being the session.
    priority = {
        "gnome-shell": 0,
        "kwin_wayland": 1,
        "sway": 2,
        "hyprland": 3,
        "niri": 4,
        "river": 5,
        "wayfire": 6,
        "labwc": 7,
        "cosmic-comp": 8,
        "weston": 9,
        "kwin_x11": 10,
        "mutter": 11,
    }
    matches = [
        (priority.get(comm, 99), pid, comm, env)
        for pid, comm, env in processes
        if _norm(comm) in {_norm(name) for name in _COMPOSITORS}
    ]
    for _, _pid, comm, env in sorted(matches):
        return _COMPOSITORS.get(comm, _norm(comm)), env
    return "", {}


def _loginctl_session() -> dict[str, str]:
    """Read Type/Desktop/Name for this user's graphical session from logind."""
    loginctl = shutil.which("loginctl")
    if not loginctl:
        return {}
    session_id = os.environ.get("XDG_SESSION_ID", "")
    try:
        if not session_id:
            listing = subprocess.run(
                [loginctl, "list-sessions", "--no-legend", "--no-pager"],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            uid = str(os.getuid())
            for line in listing.stdout.splitlines():
                fields = line.split()
                if len(fields) >= 3 and fields[2] == uid:
                    session_id = fields[0]
                    break
        if not session_id:
            return {}
        shown = subprocess.run(
            [loginctl, "show-session", session_id, "-p", "Type", "-p", "Desktop", "-p", "Name"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}

    result: dict[str, str] = {}
    for line in shown.stdout.splitlines():
        key, _, value = line.partition("=")
        if key in {"Type", "Desktop", "Name"} and value:
            result[key] = value
    return result


def detect_session() -> SessionInfo:
    """Combine environment, logind and process discovery into one session."""
    if is_windows():
        return SessionInfo(
            session_type="windows",
            desktop="windows",
            compositor="windows",
            source="platform",
        )
    env = os.environ
    compositor, compositor_env = _compositor_from_processes()
    logind = _loginctl_session()

    session_type = (
        env.get("XDG_SESSION_TYPE")
        or logind.get("Type", "")
        or compositor_env.get("XDG_SESSION_TYPE", "")
    ).lower()
    desktop = _desktop_tokens(
        env.get("XDG_CURRENT_DESKTOP", ""),
        env.get("XDG_SESSION_DESKTOP", ""),
        env.get("DESKTOP_SESSION", ""),
        logind.get("Desktop", ""),
        compositor_env.get("XDG_CURRENT_DESKTOP", ""),
    )

    runtime_dir = env.get("XDG_RUNTIME_DIR", "") or compositor_env.get(
        "XDG_RUNTIME_DIR", ""
    )
    if not runtime_dir and hasattr(os, "getuid"):
        runtime_dir = f"/run/user/{os.getuid()}"
    wayland_display = env.get("WAYLAND_DISPLAY", "") or compositor_env.get(
        "WAYLAND_DISPLAY", ""
    )
    display = env.get("DISPLAY", "") or compositor_env.get("DISPLAY", "")
    dbus_address = env.get("DBUS_SESSION_BUS_ADDRESS", "") or compositor_env.get(
        "DBUS_SESSION_BUS_ADDRESS", ""
    )
    xauthority = env.get("XAUTHORITY", "") or compositor_env.get("XAUTHORITY", "")
    sway_socket = env.get("SWAYSOCK", "") or compositor_env.get("SWAYSOCK", "")
    hyprland_signature = env.get(
        "HYPRLAND_INSTANCE_SIGNATURE", ""
    ) or compositor_env.get("HYPRLAND_INSTANCE_SIGNATURE", "")

    if runtime_dir and Path(runtime_dir).is_dir():
        if not wayland_display:
            sockets = sorted(Path(runtime_dir).glob("wayland-*"))
            if sockets:
                wayland_display = sockets[0].name
        if not dbus_address and (Path(runtime_dir) / "bus").exists():
            dbus_address = f"unix:path={Path(runtime_dir) / 'bus'}"
        if not sway_socket:
            candidates = sorted(
                Path(runtime_dir).glob("sway-ipc.*.sock"),
                key=lambda item: item.stat().st_mtime,
            )
            if candidates:
                sway_socket = str(candidates[-1])
        if not hyprland_signature:
            hypr_dir = Path(runtime_dir) / "hypr"
            if hypr_dir.is_dir():
                signatures = sorted(
                    (item.name for item in hypr_dir.iterdir() if item.is_dir()),
                    key=lambda name: (hypr_dir / name).stat().st_mtime,
                )
                if signatures:
                    hyprland_signature = signatures[-1]
    if not display and Path("/tmp/.X11-unix/X0").exists():
        display = ":0"
    if not session_type:
        session_type = "wayland" if wayland_display else ("x11" if display else "")
    if not compositor:
        lowered = desktop.lower()
        for name in ("hyprland", "sway", "gnome", "kde", "plasma", "xfce", "cinnamon"):
            if name in lowered:
                compositor = "kde" if name == "plasma" else name
                break

    source = "environment"
    if compositor_env:
        source = "process"
    elif logind:
        source = "logind"

    return SessionInfo(
        session_type=session_type,
        desktop=desktop,
        compositor=compositor,
        wayland_display=wayland_display,
        display=display,
        dbus_address=dbus_address,
        runtime_dir=runtime_dir,
        xauthority=xauthority,
        sway_socket=sway_socket,
        hyprland_signature=hyprland_signature,
        source=source,
    )


def session_environment(session: SessionInfo | None = None) -> dict[str, str]:
    """Return the variables a child process needs to reach the compositor."""
    session = session or detect_session()
    if session.is_windows:
        return {}
    env: dict[str, str] = {}
    if session.wayland_display:
        env["WAYLAND_DISPLAY"] = session.wayland_display
    if session.display:
        env["DISPLAY"] = session.display
    if session.runtime_dir:
        env["XDG_RUNTIME_DIR"] = session.runtime_dir
    if session.session_type:
        env["XDG_SESSION_TYPE"] = session.session_type
    if session.desktop:
        env["XDG_CURRENT_DESKTOP"] = session.desktop
    if session.dbus_address:
        env["DBUS_SESSION_BUS_ADDRESS"] = session.dbus_address
    if session.xauthority:
        env["XAUTHORITY"] = session.xauthority
    if session.sway_socket:
        env["SWAYSOCK"] = session.sway_socket
    if session.hyprland_signature:
        env["HYPRLAND_INSTANCE_SIGNATURE"] = session.hyprland_signature
    return env


def wait_for_session(timeout: float = 180.0, poll: float = 1.0) -> SessionInfo:
    """Block until a graphical session exists, or ``timeout`` elapses.

    A systemd user unit at ``default.target`` can start before the compositor.
    Waiting here is deliberate: exiting immediately would make login races
    look like a broken install, and starting the watcher without a compositor
    makes it fall back to a backend that cannot see anything. On Windows the
    user session is already graphical, so this returns immediately.
    """
    deadline = time.monotonic() + max(0.0, timeout)
    session = detect_session()
    while not session.has_graphics and time.monotonic() < deadline:
        time.sleep(poll)
        session = detect_session()
    return session


def support_status() -> SupportStatus:
    """Classify this machine for the ActivityWatch feature."""
    arch = arch_key() or platform.machine()
    libc = libc_description()
    systemd = systemd_user_available()

    if is_windows():
        session = detect_session()
        if arch_key() != "x86_64":
            return SupportStatus(
                supported=False,
                reason=(
                    "ActivityWatch on Windows currently supports x86_64 only "
                    f"(detected {platform.machine()})."
                ),
                arch=arch,
                libc=libc,
                systemd=False,
                session=session,
            )
        return SupportStatus(
            supported=True,
            reason="",
            arch=arch,
            libc=libc,
            systemd=False,
            session=session,
        )
    if not is_linux():
        return SupportStatus(
            supported=False,
            reason="ActivityWatch tracking is only supported on Linux and Windows.",
            arch=arch,
            libc=libc,
            systemd=systemd,
        )
    session = detect_session()
    if arch_key() is None:
        return SupportStatus(
            supported=False,
            reason=f"Unsupported CPU architecture: {platform.machine()}.",
            arch=arch,
            libc=libc,
            systemd=systemd,
            session=session,
        )
    if not session.has_graphics:
        return SupportStatus(
            supported=False,
            reason="No graphical Wayland/X11 session was detected.",
            arch=arch,
            libc=libc,
            systemd=systemd,
            session=session,
        )
    return SupportStatus(
        supported=True,
        reason="",
        arch=arch,
        libc=libc,
        systemd=systemd,
        session=session,
    )


def autostart_mechanism(session: SessionInfo | None = None) -> str:
    """Return the mechanism that will start the tracker at the next login."""
    if is_windows():
        return "registry-startup"
    if not is_linux():
        return "unsupported"
    if systemd_user_available():
        return "systemd-user"
    session = session or detect_session()
    desktop = session.desktop.lower()
    if any(name in desktop for name in _XDG_AUTOSTART_DESKTOPS):
        return "xdg-autostart"
    return "manual"


def manual_autostart_hint() -> str:
    """The one line a user of a non-systemd wlroots session has to add."""
    from system_sl.utils.autostart import CrossPlatformAutostart

    command = " ".join(CrossPlatformAutostart("SL-ActivityWatch", ["--aw-bg"]).command_args())
    session = detect_session()
    if session.compositor == "hyprland":
        return f"exec-once = {command}"
    return f"exec {command}"


def _focused_sway_node(node: dict) -> int | None:
    if node.get("focused") and node.get("type") in {"con", "floating_con"}:
        return node.get("id")
    for child in node.get("nodes", []) + node.get("floating_nodes", []):
        found = _focused_sway_node(child)
        if found is not None:
            return found
    return None


def _visible_sway_node(node: dict) -> int | None:
    """The first visible toplevel on the focused workspace.

    When the workspace itself has focus (for example right after closing the
    last window, or after a focus reset) no container is ``focused``.  A
    watcher cannot learn anything in that state, so the nudge focuses a
    visible window on the same workspace.
    """
    if node.get("type") == "workspace" and node.get("focused"):
        for child in node.get("nodes", []) + node.get("floating_nodes", []):
            if child.get("type") in {"con", "floating_con"}:
                return child.get("id")
    for child in node.get("nodes", []) + node.get("floating_nodes", []):
        found = _visible_sway_node(child)
        if found is not None:
            return found
    return None


def _all_sway_nodes(node: dict, found: list[int]) -> None:
    if node.get("type") in {"con", "floating_con"} and node.get("id") is not None:
        found.append(node["id"])
    for child in node.get("nodes", []) + node.get("floating_nodes", []):
        _all_sway_nodes(child, found)


def _hyprland_clients(hyprctl: str, env: dict[str, str]) -> list[str]:
    result = subprocess.run(
        [hyprctl, "-j", "clients"],
        capture_output=True,
        text=True,
        timeout=3,
        check=False,
        env=env,
    )
    if result.returncode != 0:
        return []
    try:
        clients = json.loads(result.stdout or "[]")
    except ValueError:
        return []
    addresses = []
    for client in clients:
        if client.get("mapped") is False or client.get("hidden") is True:
            continue
        address = client.get("address")
        if address:
            addresses.append(address)
    return addresses


# KWin exposes no toplevel protocol, so aw-awatcher drives it through a KWin
# script that reports on ``workspace.windowActivated``. That signal fires only
# on a *change* of focus, so a watcher started while a window is already focused
# records nothing until the user switches windows. Re-assigning
# ``workspace.activeWindow`` (a read-write property that calls
# Workspace::activateWindow) makes KWin emit it; ``force`` first activates
# another window and then the original, guaranteeing a transition.
_KWIN_NUDGE_SCRIPT = """\
(function () {
    var w = workspace.activeWindow;
    var list = workspace.stackingOrder || (workspace.clientList ? workspace.clientList() : []);
    var others = list.filter(function (c) { return c !== w; });
    if (FORCE && others.length) {
        workspace.activeWindow = others[0];
    }
    if (w) {
        workspace.activeWindow = w;
    }
})();
"""


def _kwin_dbus_tool() -> tuple[str, str] | None:
    """Return ``(binary, style)`` for a KWin scripting call, or None."""
    for name in ("qdbus6", "qdbus"):
        binary = shutil.which(name)
        if binary:
            return binary, "qdbus"
    binary = shutil.which("dbus-send")
    if binary:
        return binary, "dbus-send"
    return None


def _kwin_method(
    tool_style: tuple[str, str],
    object_path: str,
    interface: str,
    method: str,
    args: tuple[str, ...] = (),
) -> str | None:
    """Call one method on KWin's session bus; return stdout, or None on failure."""
    tool, style = tool_style
    if style == "qdbus":
        command = [tool, "org.kde.KWin", object_path, f"{interface}.{method}", *args]
    else:
        command = [
            tool,
            "--session",
            "--dest=org.kde.KWin",
            "--type=method_call",
            "--print-reply",
            object_path,
            f"{interface}.{method}",
            *[f"string:{arg}" for arg in args],
        ]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=3, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout


def _first_int(text: str) -> int | None:
    match = re.search(r"-?\d+", text or "")
    return int(match.group(0)) if match else None


def _kwin_nudge(force: bool) -> bool:
    """Load a one-shot KWin script that re-activates the active window."""
    tool_style = _kwin_dbus_tool()
    if tool_style is None:
        return False
    script = _KWIN_NUDGE_SCRIPT.replace("FORCE", "true" if force else "false")
    name = "sl_aw_nudge"
    try:
        with tempfile.NamedTemporaryFile(
            "w", prefix="sl-nudge-", suffix=".js", delete=False
        ) as handle:
            handle.write(script)
            path = handle.name
    except OSError:
        return False

    try:
        loaded = _kwin_method(
            tool_style, "/Scripting", "org.kde.kwin.Scripting", "loadScript", (path, name)
        )
        number = _first_int(loaded or "")
        if number is None:
            return False
        try:
            session_version = int(os.environ.get("KDE_SESSION_VERSION", "6") or "6")
        except ValueError:
            session_version = 6
        run_path = (
            f"/Scripting/Script{number}" if session_version >= 6 else f"/{number}"
        )
        return (
            _kwin_method(tool_style, run_path, "org.kde.kwin.Script", "run") is not None
        )
    finally:
        _kwin_method(
            tool_style, "/Scripting", "org.kde.kwin.Scripting", "unloadScript", (name,)
        )
        try:
            os.unlink(path)
        except OSError:
            pass


def nudge_focused_window(
    session: SessionInfo | None = None, *, force: bool = False
) -> bool:
    """Make a wlroots compositor announce an active toplevel.

    ``zwlr_foreign_toplevel_manager_v1`` only sends the ``activated`` state
    when focus *changes*.  A watcher started while no window is focused sees an
    empty state and records nothing until the user switches windows.  The nudge
    focuses the current window (or the first visible window on the focused
    workspace when the workspace itself is focused), which is visually a
    no-op in the common case.

    With ``force`` it first focuses another window and then the target.  That
    produces a real ``activated`` transition even on compositors that do not
    send initial state to a newly bound client.  Other compositors poll the
    focused window themselves, so no nudge is needed there.
    """
    session = session or detect_session()
    compositor = session.compositor.lower()
    child_env = dict(os.environ)
    child_env.update(session_environment(session))

    if compositor == "sway":
        swaymsg = shutil.which("swaymsg")
        if not swaymsg:
            return False
        try:
            tree = subprocess.run(
                [swaymsg, "-t", "get_tree"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
                env=child_env,
            )
            if tree.returncode != 0:
                return False
            parsed = json.loads(tree.stdout)

            def focus(node_id: int) -> bool:
                result = subprocess.run(
                    [swaymsg, f"[con_id={node_id}]", "focus"],
                    capture_output=True,
                    timeout=3,
                    check=False,
                    env=child_env,
                )
                return result.returncode == 0

            target = _focused_sway_node(parsed) or _visible_sway_node(parsed)
            if target is None:
                return False
            if force:
                nodes: list[int] = []
                _all_sway_nodes(parsed, nodes)
                for other in nodes:
                    if other != target:
                        focus(other)
                        break
            return focus(target)
        except (OSError, ValueError, subprocess.SubprocessError):
            return False

    if compositor == "hyprland":
        hyprctl = shutil.which("hyprctl")
        if not hyprctl:
            return False
        try:
            active = subprocess.run(
                [hyprctl, "-j", "activewindow"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
                env=child_env,
            )
            address = json.loads(active.stdout or "{}").get("address")
            clients = _hyprland_clients(hyprctl, child_env)
            if not address:
                if not clients:
                    return False
                address = clients[0]
            if force:
                for other in clients:
                    if other != address:
                        subprocess.run(
                            [hyprctl, "dispatch", "focuswindow", f"address:{other}"],
                            capture_output=True,
                            timeout=3,
                            check=False,
                            env=child_env,
                        )
                        break
            result = subprocess.run(
                [hyprctl, "dispatch", "focuswindow", f"address:{address}"],
                capture_output=True,
                timeout=3,
                check=False,
                env=child_env,
            )
            return result.returncode == 0
        except (OSError, ValueError, subprocess.SubprocessError):
            return False

    if compositor == "kde":
        return _kwin_nudge(force)

    return False
