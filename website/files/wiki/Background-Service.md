# Background Service

The background service keeps you on track with hourly desktop notifications while the main window is closed.

## How it works

`BackgroundServiceController` (in `system_sl/services/background_service.py`) uses a `QTimer` that fires every hour (3,600,000 ms). On each tick it:

1. Re-runs the priority engine to refresh task scores.
2. Picks the top-priority task.
3. Displays it in a HUD-style `SystemNotification` window with its sound.

## Running it manually

```bash
uv run system-sl --bg
```

## Autostart

The GUI has a checkbox under **Settings** that toggles autostart on login:

- **Linux**: a `.desktop` entry in `~/.config/autostart/` launching `system-sl --bg`
- **macOS**: a LaunchAgent plist
- **Windows**: a Registry `Run` key

Autostart is implemented for all three platforms but is currently tested on Linux.

Autostart only controls whether the notifier is launched at login. It does
**not** decide whether reminders are shown. The separate **Notifications**
checkbox under **Settings** does that, and its value is stored as
`notifications_enabled` in `AppConfig.conf`:

- Reminders off: the GUI starts no notifier, and `--bg` exits immediately even
  if an autostart entry still exists.
- Reminders on: the GUI runs the notifier while it is open; `--bg` delivers the
  login reminder.
- `BackgroundServiceController` re-reads the preference on every tick, so a
  notifier that is already running stops as soon as reminders are switched off.

A user upgrading from a version without `notifications_enabled` falls back to
their autostart setting, so someone who had autostart off does not suddenly
start receiving reminders.

Only one notifier runs per user. It takes a lock file in the data directory, so
the GUI and a `--bg` process cannot both deliver the same reminder. A process
without the lock skips its notifications and takes over on its next tick if the
holder exits.

## Custom notification sounds

Place `.mp3` or `.wav` files in the `sounds/` folder inside the system-sl data directory:

- Linux/macOS: `~/.config/system-sl/sounds/`
- Windows: `%APPDATA%\system-sl\sounds\`

The GUI lets you preview sounds and set the one used for notifications. Files are validated for duration before use.

## ActivityWatch supervisor

ActivityWatch tracking is a separate long-lived process, `system-sl --aw-bg`. It starts the managed `aw-server-rust` (on a private per-user port) and then supervises the platform watcher(s): `aw-awatcher` on Linux, or the separate official `aw-watcher-window.exe` and `aw-watcher-afk.exe` on Windows x86_64. Either child is restarted if it exits. It does not use the notifier's lock, database or settings. On Linux login it is started by a systemd user unit or XDG autostart; on Windows it is registered under `HKCU\Software\Microsoft\Windows\CurrentVersion\Run\SL-ActivityWatch`. See [ActivityWatch Tracking](ActivityWatch).
