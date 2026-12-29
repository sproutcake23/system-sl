"""Launch a Chromium-family browser for Spider's CDP connection.

Spider's Python bindings can only connect to an existing Chrome DevTools
endpoint (``with_chrome_connection``) or rely on Spider's own launcher, which
does not accept an explicit executable path. Deep Research needs to drive the
browser the user already has (or the optional pinned Chrome Headless Shell
download), so we start it ourselves with a private temporary profile and a
CDP debugging port, then hand Spider the loopback endpoint.

The browser is started with the research guard proxy as its
``--proxy-server`` (and the implicit loopback bypass disabled) so every
request the browser makes is checked by the same pre-fetch SSRF guard as the
HTTP crawler. It is a private throwaway profile: no user cookies, history or
extensions are touched.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

from system_sl.research.browser_detect import BrowserChoice, resolve_channel_path


class BrowserUnavailableError(RuntimeError):
    """No launchable Chromium-family browser is installed."""


def resolve_browser_executable(choice: BrowserChoice) -> Path | None:
    """Return the executable to launch for *choice*, or None when unavailable."""
    if choice.kind == "executable":
        raw = (choice.executable_path or "").strip()
        if not raw:
            return None
        candidate = Path(raw)
        if candidate.is_file():
            return candidate
        found = shutil.which(raw)
        return Path(found) if found else None
    if choice.kind == "channel" and choice.channel:
        return resolve_channel_path(choice.channel)
    if choice.kind == "bundled":
        try:
            from system_sl.research.browser_install import installed_browser_path

            return installed_browser_path()
        except Exception:
            return None
    return None


class BrowserSession:
    """A headless Chromium process exposing a CDP endpoint on loopback."""

    def __init__(self, executable: Path, proxy_url: str = "", timeout_s: float = 20.0):
        self.executable = executable
        self.proxy_url = proxy_url
        self.timeout_s = timeout_s
        self.endpoint = ""
        self.process: subprocess.Popen | None = None
        self._profile_dir: str = ""

    def start(self) -> "BrowserSession":
        profile = tempfile.mkdtemp(prefix="system-sl-research-browser-")
        self._profile_dir = profile
        args = [
            str(self.executable),
            "--headless=new",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-component-update",
            "--disable-sync",
            "--mute-audio",
            "--remote-debugging-port=0",
            f"--user-data-dir={profile}",
            "about:blank",
        ]
        if self.executable.name.lower().startswith("chrome-headless-shell"):
            # The headless shell is already headless; --headless=new is a no-op
            # on most builds but some shells reject unknown new-mode flags.
            args = [arg for arg in args if arg != "--headless=new"]
        if self.proxy_url:
            args.insert(1, f"--proxy-server={self.proxy_url}")
            # Chrome silently bypasses localhost by default; <-loopback>
            # removes that bypass so private targets still hit the guard proxy.
            args.insert(2, "--proxy-bypass-list=<-loopback>")
        if (hasattr(os, "geteuid") and os.geteuid() == 0) or os.environ.get("SYSTEM_SL_CHROMIUM_NO_SANDBOX") == "1":
            args.insert(1, "--no-sandbox")
        env = dict(os.environ)
        for var in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"):
            env[var] = ""
        try:
            self.process = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                start_new_session=(os.name == "posix"),
            )
        except OSError as exc:
            self._cleanup_profile()
            raise BrowserUnavailableError(f"Could not start browser {self.executable}: {exc}") from exc
        port_file = Path(profile) / "DevToolsActivePort"
        deadline = time.monotonic() + max(1.0, self.timeout_s)
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                code = self.process.returncode
                self.close()
                raise BrowserUnavailableError(
                    f"Browser exited early with status {code}: {self.executable}"
                )
            if port_file.is_file():
                try:
                    first_line = port_file.read_text(encoding="utf-8").splitlines()[0].strip()
                    port = int(first_line)
                except (OSError, ValueError, IndexError):
                    port = 0
                if port > 0:
                    endpoint = f"http://127.0.0.1:{port}"
                    if self._cdp_ready(endpoint):
                        self.endpoint = endpoint
                        return self
            time.sleep(0.1)
        self.close()
        raise BrowserUnavailableError(f"Browser did not expose a DevTools endpoint: {self.executable}")

    @staticmethod
    def _cdp_ready(endpoint: str) -> bool:
        try:
            with urllib.request.urlopen(endpoint + "/json/version", timeout=0.5) as response:
                return response.status == 200
        except Exception:
            return False

    def close(self) -> None:
        process = self.process
        self.process = None
        if process is not None and process.poll() is None:
            try:
                if os.name == "posix":
                    os.killpg(os.getpgid(process.pid), signal.SIGTERM)
                else:
                    process.terminate()
            except Exception:
                with contextlib.suppress(Exception):
                    process.terminate()
            try:
                process.wait(timeout=5)
            except Exception:
                with contextlib.suppress(Exception):
                    if os.name == "posix":
                        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                    else:
                        process.kill()
                with contextlib.suppress(Exception):
                    process.wait(timeout=2)
        self._cleanup_profile()

    def _cleanup_profile(self) -> None:
        profile = self._profile_dir
        self._profile_dir = ""
        if profile:
            shutil.rmtree(profile, ignore_errors=True)

    def __enter__(self) -> "BrowserSession":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.close()


def start_browser(choice: BrowserChoice, proxy_url: str = "", timeout_s: float = 20.0) -> BrowserSession:
    """Resolve and launch *choice*; raises BrowserUnavailableError when absent."""
    executable = resolve_browser_executable(choice)
    if executable is None:
        raise BrowserUnavailableError(f"No usable browser for {choice.label}")
    return BrowserSession(executable, proxy_url=proxy_url, timeout_s=timeout_s).start()
