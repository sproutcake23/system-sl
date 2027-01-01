import logging
import os
import platform
import plistlib
import shlex
import shutil
import subprocess
import sys
from pathlib import Path


def desktop_exec_quote(arg: str) -> str:
    escaped = "".join("\\" + c if c in '"`$\\' else c for c in str(arg))
    return '"' + escaped.replace("%", "%%") + '"'


log = logging.getLogger(__name__)


def linux_autostart_dir() -> str:
    """The XDG autostart directory, honouring ``XDG_CONFIG_HOME``."""
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "autostart")


class CrossPlatformAutostart:
    def __init__(self, app_name: str = "SL-Notifier", exec_args: list[str] | None = None):
        self.app_name = app_name
        self.exec_args = exec_args if exec_args is not None else ["--bg"]
        self.os_type = platform.system()

    def _get_exec_args(self) -> list[str]:
        if getattr(sys, "frozen", False):
            appimage = os.environ.get("APPIMAGE")
            if appimage and os.path.isfile(appimage):
                return [os.path.abspath(appimage), *self.exec_args]
            return [os.path.abspath(sys.executable), *self.exec_args]

        # A source checkout runs through the console script or ``entry.py``.
        # ``sys.argv[0]`` is not always the program to launch: ``python -c``
        # sets it to "-c", a launcher may pass a bare name, and an empty value
        # turns into a directory. A unit built from that never starts, so only
        # accept a path that is an executable file, then fall back to the
        # installed console script and finally to ``python -m entry``.
        argv0 = sys.argv[0] if sys.argv else ""
        script_path = os.path.abspath(argv0) if argv0 else ""
        if script_path.endswith(".py") and os.path.isfile(script_path):
            return [os.path.abspath(sys.executable), script_path, *self.exec_args]

        for candidate in (script_path, shutil.which("system-sl")):
            if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return [candidate, *self.exec_args]

        return [
            os.path.abspath(sys.executable),
            "-m",
            "system_sl.frontend.gui.entry",
            *self.exec_args,
        ]

    def command_args(self) -> list[str]:
        """The public argument vector this entry should launch."""
        return self._get_exec_args()

    def _get_exec_cmd(self) -> str:
        program, *rest = self._get_exec_args()
        parts = [f'"{program}"'] + [
            f'"{a}"' if not a.startswith("-") else a for a in rest
        ]
        return " ".join(parts)

    def _desktop_exec(self) -> str:
        return " ".join(
            a if a.startswith("-") else desktop_exec_quote(a)
            for a in self._get_exec_args()
        )

    def recorded_command(self) -> str | None:
        try:
            if self.os_type == "Windows":
                import winreg
                key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_READ)
                value, _ = winreg.QueryValueEx(key, self.app_name)
                return value

            elif self.os_type == "Linux":
                desktop_path = os.path.join(
                    linux_autostart_dir(), f"{self.app_name.lower()}.desktop"
                )
                with open(desktop_path) as f:
                    for line in f:
                        if line.startswith("Exec="):
                            return line[len("Exec="):].strip().replace("%%", "%")

            elif self.os_type == "Darwin":
                plist_path = os.path.expanduser(f"~/Library/LaunchAgents/com.{self.app_name.lower()}.plist")
                with open(plist_path, "rb") as f:
                    return shlex.join(plistlib.load(f).get("ProgramArguments", []))
        except (OSError, plistlib.InvalidFileException):
            pass
        return None

    def recorded_executable(self) -> Path | None:
        args = self.recorded_args()
        return Path(args[0]) if args else None

    def recorded_args(self) -> list[str] | None:
        """Return the full recorded argument vector, not only the executable.

        Comparing only the executable missed a changed virtualenv script path:
        the executable (python) stayed valid while the script it launched had
        been deleted.
        """
        command = self.recorded_command()
        if not command:
            return None
        try:
            if self.os_type == "Windows":
                parts = shlex.split(command.replace("%%", "%"), posix=False)
                return [
                    part[1:-1]
                    if len(part) >= 2 and part[0] == part[-1] == '"'
                    else part
                    for part in parts
                ]
            return shlex.split(command.replace("%%", "%"), posix=True)
        except ValueError:
            return None

    def is_enabled(self) -> bool:
        if self.os_type == "Windows":
            import winreg
            try:
                key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_READ)
                winreg.QueryValueEx(key, self.app_name)
                return True
            except FileNotFoundError:
                return False

        elif self.os_type == "Linux":
            autostart_dir = linux_autostart_dir()
            return os.path.exists(os.path.join(autostart_dir, f"{self.app_name.lower()}.desktop"))

        elif self.os_type == "Darwin":
            plist_path = os.path.expanduser(f"~/Library/LaunchAgents/com.{self.app_name.lower()}.plist")
            return os.path.exists(plist_path)

        return False

    def enable(self) -> bool:
        exec_cmd = self._get_exec_cmd()
        exec_args = self._get_exec_args()

        if self.os_type == "Windows":
            import winreg
            try:
                key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_SET_VALUE)
                winreg.SetValueEx(key, self.app_name, 0, winreg.REG_SZ, exec_cmd)
                return True
            except Exception as e:
                log.error("Windows Registry error: %s", e)
                return False

        elif self.os_type == "Linux":
            autostart_dir = linux_autostart_dir()
            os.makedirs(autostart_dir, exist_ok=True)
            desktop_path = os.path.join(autostart_dir, f"{self.app_name.lower()}.desktop")

            base_dir = ""
            if not getattr(sys, "frozen", False):
                base_dir = os.path.abspath(os.path.dirname(sys.argv[0]))
                while base_dir != "/" and not os.path.exists(os.path.join(base_dir, ".venv")):
                    base_dir = os.path.dirname(base_dir)
                if base_dir == "/":
                    base_dir = os.path.abspath(os.path.dirname(sys.argv[0]))

            exec_cmd = self._desktop_exec()
            path_line = f"Path={base_dir}\n" if base_dir else ""
            try:
                with open(desktop_path, "w") as f:
                    f.write(
                        "[Desktop Entry]\n"
                        "Type=Application\n"
                        f"Name={self.app_name}\n"
                        f"Exec={exec_cmd}\n"
                        + path_line
                        + "Hidden=false\n"
                        "NoDisplay=false\n"
                        "X-GNOME-Autostart-enabled=true\n"
                    )
                return True
            except Exception as e:
                log.error("Linux Autostart error: %s", e)
                return False

        elif self.os_type == "Darwin":
            label = f"com.{self.app_name.lower()}"
            plist_path = os.path.expanduser(f"~/Library/LaunchAgents/{label}.plist")
            plist = {
                "Label": label,
                "ProgramArguments": exec_args,
                "RunAtLoad": True,
            }
            try:
                os.makedirs(os.path.dirname(plist_path), exist_ok=True)
                if os.environ.get("XPC_SERVICE_NAME") == label:
                    with open(plist_path, "wb") as f:
                        plistlib.dump(plist, f)
                    return True
                subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", plist_path], capture_output=True)
                with open(plist_path, "wb") as f:
                    plistlib.dump(plist, f)
                loaded = subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", plist_path], capture_output=True)
                if loaded.returncode != 0:
                    log.error("macOS launchctl bootstrap failed: %s", loaded.stderr.decode(errors="replace"))
                    return False
                return True
            except Exception as e:
                log.error("macOS LaunchAgent error: %s", e)
                return False

        return False

    def disable(self) -> bool:
        if self.os_type == "Windows":
            import winreg
            try:
                key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_SET_VALUE)
                winreg.DeleteValue(key, self.app_name)
                return True
            except FileNotFoundError:
                return True
            except Exception as e:
                log.error("Windows Registry error: %s", e)
                return False

        elif self.os_type == "Linux":
            desktop_path = os.path.join(
                linux_autostart_dir(), f"{self.app_name.lower()}.desktop"
            )
            try:
                os.remove(desktop_path)
            except FileNotFoundError:
                pass
            except OSError as e:
                log.error("Could not remove the autostart entry %s: %s", desktop_path, e)
                return False
            return True

        elif self.os_type == "Darwin":
            plist_path = os.path.expanduser(f"~/Library/LaunchAgents/com.{self.app_name.lower()}.plist")
            if os.path.exists(plist_path):
                subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", plist_path], capture_output=True)
                os.remove(plist_path)
            return True

        return False

    def toggle(self) -> bool:
        if self.is_enabled():
            return not self.disable()
        return self.enable()

    def ensure_synced(self) -> bool:
        """Enable autostart if missing, or repair a stale executable/args.

        The full command is compared: an AppImage move changes the executable,
        while a virtualenv rebuild or repository move changes the script path
        while leaving ``python`` itself valid.
        """
        if not self.is_enabled():
            return self.enable()
        recorded = self.recorded_args()
        if recorded is None:
            return self.enable()
        return self.enable() if recorded != self._get_exec_args() else True
