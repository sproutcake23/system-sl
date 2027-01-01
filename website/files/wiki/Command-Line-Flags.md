# Command-Line Flags

The SYSTEM is a desktop application with no command-line interface of its own. These are the flags you can launch it with.

## Launching the desktop app

```bash
uv run system-sl
```

Or, if installed globally:

```bash
system-sl
```

On first launch the optional Player Profile wizard opens, then the main window. Tasks, ranking and reminders work without a chatbot provider; the chat panel asks for a provider, model and API key the first time you send a message. The settings are saved to `llm_config.json` in the system-sl data directory, and the API key to your system keyring. Change them later under **Settings → LLM**.

## Background notifier mode

```bash
uv run system-sl --bg
```

This runs only the hourly task notifier — it never opens the main menu. This is the mode used by the autostart entry. See [Background Service](Background-Service).

## ActivityWatch tracking

```bash
uv run system-sl --aw-bg
```

Runs the ActivityWatch supervisor: it starts the managed `aw-server-rust` and the platform watcher(s) for this user — `aw-awatcher` on Linux, or `aw-watcher-window.exe` and `aw-watcher-afk.exe` on Windows x86_64 — then supervises them until logout. It is a singleton, so running it twice is harmless. This is the command the login autostart entry uses (systemd/XDG on Linux, Registry `Run` on Windows). See [ActivityWatch Tracking](ActivityWatch).

On a Linux compositor without systemd, add `exec system-sl --aw-bg` (sway, river, Wayfire, labwc) or `exec-once = system-sl --aw-bg` (Hyprland) to the compositor config instead.

## Desktop integration (AppImage)

```bash
./system-sl-*.AppImage --install-desktop
```

Moves the AppImage to `~/Applications` and adds a menu entry for it. **Settings → Install App** does the same from inside the running AppImage.

## Checking a build

```bash
system-sl --check-ocr [report-file]
system-sl --check-gui [report-file]
system-sl --check-theme [report-file]
system-sl --check-activitywatch [--json]
system-sl --check-web-search
system-sl --check-research
```

`--check-ocr` reads a generated scanned PDF. `--check-gui` opens the main window, loads a notification sound, and confirms the Google Tasks API description is present. `--check-theme` runs the bundled wallust on a generated image and verifies that it produces a complete Dynamic palette. `--check-activitywatch` starts a throw-away ActivityWatch server and the real platform watcher(s) — `aw-awatcher` on Linux, the separate window and AFK watchers on Windows — then reports whether the session, binaries and autostart are working; an optional report-file path right after the flag writes the report to disk, and `--json` makes it machine-readable. `--check-web-search` confirms the bundled DDGS search library, its native HTTP backend, and the bundled SearXNG templates made it into the build. `--check-research` confirms the Deep Research packaging: the worker manifest is bundled, and — because the crawler is a separate download (see [Building and Releasing](Building-and-Releasing#deep-research-worker)) — that Crawl4AI/Playwright/Spider are *not* in the main binary. See [ActivityWatch Tracking](ActivityWatch#checking-that-it-works). Each exit code is `0` on success and `1` on failure. They print the result and also write it to `report-file` if you give one, which is the only way to see it on Windows.

## Building a standalone executable

```bash
uv run build-sl
```

Produces a one-file executable in `dist/`. See [Building and Releasing](Building-and-Releasing).
