# ActivityWatch Tracking

THE SYSTEM can run [ActivityWatch](https://activitywatch.net/) in the background
and record which window is active and whether you are at the keyboard. The data
stays on your machine in a SQLite database; nothing is uploaded.

On first run THE SYSTEM checks whether an ActivityWatch server is already
running or installed on this machine. If one is, it uses it in place and
leaves its setup untouched. If none is found, it offers a one-time download
of the managed binaries (see below), using your own server instead, or
skipping tracking entirely. With the managed install present, tracking is
**on by default** on supported Linux installs. Turn it off with
**Settings → ActivityWatch Tracking**; the checkbox also removes the login
autostart entry and stops the running tracker. Turning it back on starts it
immediately and registers it for the next login.

## What is recorded

- **Active window** — application id and window title (`currentwindow` bucket)
- **AFK state** — active, idle, or locked (`afkstatus` bucket)

The server listens on `127.0.0.1` only. Each user gets a private port and
database, so two accounts on the same laptop never share data:

| Item | Per-user location |
|---|---|
| Server / watcher binaries | `$XDG_DATA_HOME/system-sl/activitywatch/bin/` (usually `~/.local/share/...`) |
| Database | `$XDG_DATA_HOME/system-sl/activitywatch/sqlite.db` |
| Activity index | `$XDG_DATA_HOME/system-sl/activitywatch/derived/activity.db` |
| Settings (port, idle timeout, break threshold) | `$XDG_CONFIG_HOME/system-sl/aw_settings.json` (usually `~/.config/...`) |
| Supervisor log | `$XDG_CONFIG_HOME/system-sl/system-sl-aw.log` |
| Port | `5601 + (uid % 99)`, kept stable in the settings file |

The data directory is `0700` and the databases are `0600`. Older installs
that created them with a world-readable mode are repaired automatically when
the supervisor starts or the Activity window opens.

Port `5600` is never used: that is upstream ActivityWatch's default, and two
independent trackers must not share one server. If you also run upstream
ActivityWatch, both record separately.

## Activity window

Open **Activity** in the sidebar for a digital-wellbeing-style view of the
selected day. The window reads a small local index built from the raw tracker
events:

- **Focus and active time** — *focus* is the time a window was open, including
  short pauses. *Active* removes every minute the tracker marked away or idle,
  even the short ones. Both totals appear in the header and inside the donut.
- **Applications donut** — focus share per app, largest first. Click a segment
  to open that app; apps outside the top six roll into **Other**.
- **Day band** — one stacked strip across the day, like a screen-time overview.
  App-coloured segments show where the day went; rapid app switching is
  smoothed to the dominant app in short slices so the band stays readable.
  Hover for the app and time, click to select it. The rows below keep the exact
  blocks.
- **Application rows** — one lane per app with continuous app-level sessions.
  Switching window titles inside an app does not create a new stripe, and
  short visits are drawn at lower emphasis. Breaks are a quiet neutral wash
  labelled **Away**, not a hatched fence. Click a block to jump to its session,
  or a lane label to select the app.
- **Sessions first** — the selected app opens as meaningful session cards:
  time range, focus and active time, dominant title, and a title ribbon.
  Sessions under a minute collapse into “+N short visits”.
- **Window titles** — expandable per app, with totals, share and session
  ribbons. Titles under a minute group into “+N short titles”.
- **Sessions are app-level.** A session spans one application from first event
  to last. Pauses below the break threshold stay inside it; a different app in
  between still splits it. Window titles are kept as child spans inside the
  session instead of fragmenting the day.
- **Days** — use the arrows or **Today**. Today is rebuilt every minute while
  the window is open; older days are rebuilt once and kept.
- **Delete** stops tracking, turns the ActivityWatch option off, and removes
  the raw and derived databases. Turn tracking back on from Settings when you
  want it again.

### Break threshold

**Settings → ActivityWatch → Break threshold** controls how long a pause has to
last before it counts as a break (5, 10, 15, 20 or 30 minutes; default 10).
Shorter gaps stay inside the current focus session. The threshold is part of
how sessions are built, not just how they are drawn: changing it invalidates
and rebuilds the derived index from the raw events. The raw database is never
touched. ActivityWatch's watcher classifies a span as away only after its own
idle timeout (three minutes by default), so the first minutes of a pause are
still recorded as active. THE SYSTEM does not try to correct that lead; the
break threshold applies to the away spans and event gaps it actually receives.

The index is derived data, not a second source of truth. The raw ActivityWatch
database is untouched, so the bundled web UI and `--check-activitywatch` keep
working. Chrome web apps (WhatsApp, Gmail, …) are grouped under Google Chrome,
browser suffixes such as `- Google Chrome` are removed from titles, and
reverse-DNS ids such as `org.gnome.Papers` or `com.spotify.Client` are shown as
**Papers** and **Spotify** while the raw id stays in the index.

## Privacy and AI models

Activity data never reaches an AI model:

- The chatbot's tool list is fixed to tasks, goals and the Player profile; it
  has no filesystem or activity tool.
- The per-turn context block contains the date, persona and top quests only.
- Attaching a file from the ActivityWatch data directory is refused before
  extraction, including through a symlink.
- The derived index is private to the owner (`0700` directory, `0600` files).

These rules are enforced by `tests/test_activity_privacy.py`, so a future
change that adds an activity tool or copies window titles into a prompt fails
the test suite.

This is an in-app boundary. Another process running as the same user — for
example a local model runtime started outside THE SYSTEM — can still read the
SQLite file or query the localhost API. Protecting against that requires OS
sandboxing (a separate user or service sandbox), not application code. Use
**Activity → Delete** to remove what has already been recorded.

## Supported desktops

The watcher selects the best backend that the compositor exposes. The login
mechanism is chosen automatically.

| Session | Window backend | Idle/AFK backend | Login autostart |
|---|---|---|---|
| GNOME Wayland | Focused Window D-Bus extension (installed automatically) | `ext-idle-notify-v1` | systemd user unit |
| GNOME X11 | X11 | X11 screensaver | systemd user unit / XDG autostart |
| KDE Plasma 5/6 Wayland | KWin D-Bus (`/Scripting`) | `ext-idle-notify-v1` | systemd user unit |
| KDE Plasma X11 | X11 | X11 screensaver | systemd user unit / XDG autostart |
| sway | `wlr-foreign-toplevel-management-unstable-v1` | `ext-idle-notify-v1` | systemd user unit |
| Hyprland | `wlr-foreign-toplevel-management-unstable-v1` | `ext-idle-notify-v1` | systemd user unit / `exec-once` |
| river, Wayfire, labwc, niri | wlr foreign-toplevel where the compositor implements it | `ext-idle-notify-v1` | systemd user unit / manual line |
| COSMIC | cosmic toplevel protocol | `ext-idle-notify-v1` | systemd user unit |
| XFCE, Cinnamon, MATE, LXQt, LXDE, Budgie | X11 | X11 screensaver | systemd user unit / XDG autostart |
| Other Linux X11 window managers | X11 when the active window is enumerable | X11 screensaver | systemd user unit / XDG autostart |
| Windows / macOS | external server only (managed installs are Linux-only) | — | — |

On a systemd distribution the primary mechanism is the per-user unit
`~/.config/systemd/user/sl-activitywatch.service` with
`WantedBy=default.target`. `graphical-session.target` is deliberately not used:
it is inactive on a normal sway session. The daemon waits for the compositor
socket, so starting before the desktop is ready is safe.

Only one mechanism is active at a time. Enabling the unit removes a leftover
XDG entry, so GNOME and Plasma cannot start two supervisors at login.

### Desktops without systemd

XDG autostart works on GNOME, Plasma, XFCE, Cinnamon, MATE, LXQt, LXDE and
Budgie even when they are not run by systemd. Bare wlroots compositors do not
implement XDG autostart. On those, add one line to your compositor config:

**sway** (`~/.config/sway/config`), **river**, **Wayfire**, **labwc**:

```text
exec system-sl --aw-bg
```

**Hyprland** (`~/.config/hypr/hyprland.conf`):

```text
exec-once = system-sl --aw-bg
```

If you use an AppImage, use its absolute path instead of `system-sl`. A source
checkout can use the console script in the virtualenv:

```text
exec /home/you/System-SL/.venv/bin/system-sl --aw-bg
```

The daemon is a singleton per user (it holds a `flock`), so an extra line
cannot start a second tracker.

## Checking that it works

```bash
system-sl --check-activitywatch
system-sl --check-activitywatch --json
```

The check is the support command for a machine that is not yours. It starts a
throw-away server and database on a private port, runs the real watcher for a
few seconds, and reports:

- the detected session, compositor and autostart mechanism;
- the installed binary versions and SHA-256 hashes;
- the selected window and idle backends;
- a real window event and a real AFK event from the server API;
- warnings for recoverable issues (GNOME extension needs one relogin, upstream
  ActivityWatch also running, manual autostart line required);
- failures for anything that means tracking does not work.

If a tracker is already running, the check reads that one instead of starting a
second watcher: two watchers cannot share KWin's scripting interface, and the
second would abort and report a failure the machine does not have. In that case
the report marks the reused tracker and the backends are not re-detected.

It exits with `0` on success and `1` on failure. `--json` prints the same
report as machine-readable data, suitable for a bug report. The check never
touches your real database.

On wlroots compositors and KWin, the focused window is announced only when
focus changes. The supervisor focuses the current window (or the first visible
window when the workspace itself has focus), which is normally invisible. On
wlroots it uses `swaymsg`/`hyprctl`; on KDE it loads a one-shot KWin script that
re-activates the current window. If the compositor does not announce the
initial window at all, the check briefly cycles focus through another window and
back so a real event is recorded. The long-running supervisor never does that
cycle; it only needs one window.

### GNOME Wayland

GNOME does not expose window titles to normal clients. THE SYSTEM installs and
enables the bundled `focused-window-dbus@flexagoon.com` extension. GNOME Shell
loads extension code at login, so the first enable needs one log out and back
in; the check reports `needs_relogin` until then. If GNOME is newer than the
extension's declared shell versions, the installed copy's `metadata.json` is
extended for that major version; the bundled source is not modified.

### Reading the result

```text
Window backend : Wayland window (wlr-foreign-toplevel-management-unstable-v1)
Idle backend   : Wayland idle (ext-idle-notify-v1)
Window event   : {"app": "Alacritty", "title": "shell"}
AFK event      : {"status": "not-afk"}
Result: PASS
```

## Downloaded binaries

The two static musl binaries are **not bundled** in THE SYSTEM any more.
They are built from pinned upstream commits by
`packaging/activitywatch/build-musl.sh` and published as per-architecture
tarballs on `aw-v*` pre-releases (see
`.github/workflows/activitywatch-release.yml`). The app ships only
`packaging/activitywatch/manifest.json` — version pins, download URLs and
SHA-256 hashes — plus the small GNOME extension and license texts. At
runtime the pair is downloaded once (when you accept the install offer, or
enable tracking without it), hash-verified against the manifest, and
installed under `$XDG_DATA_HOME/system-sl/activitywatch/bin/`.

| Component | Upstream | Version | License |
|---|---|---|---|
| `aw-server-rust` | ActivityWatch/aw-server-rust | 0.14.0 | MPL-2.0 |
| `aw-awatcher` | 2e3s/awatcher | 0.4.0 | MPL-2.0 |
| `aw-webui` | ActivityWatch/aw-webui | pinned submodule | MPL-2.0 |
| Focused Window D-Bus | flexagoon/focused-window-dbus | vendored | MIT |

Static linking means no glibc version gate: the same binaries run on Arch,
Ubuntu, Fedora, Debian, Alpine and other musl distributions. The runtime
verifies the checksum before running a copy, so a corrupted download is refused
instead of started. License texts and provenance are in
`packaging/activitywatch/licenses/`.

`aw-server-rust` embeds the compiled `aw-webui` (Vue) assets into the binary,
so browsing to `http://127.0.0.1:<port>/` serves the full ActivityWatch UI,
not just the API.

To rebuild them (Rust musl targets, Zig 0.17 or newer, and Node.js/npm):

```bash
rustup target add x86_64-unknown-linux-musl aarch64-unknown-linux-musl
packaging/activitywatch/build-musl.sh x86_64 aarch64
python packaging/activitywatch/verify-binaries.py
```

The script clones the pinned upstream commits into `build/activitywatch-src`,
builds the pinned `aw-webui` submodule, builds with `zig cc` and Rust's
`rust-lld`, writes `packaging/activitywatch/bin/<arch>/`, and regenerates a
manifest there. The `aw-v*` workflow builds both architectures, publishes the
tarballs with per-arch manifests, and the app's own CI validates the pinned
manifest shape. After an `aw-v*` release, copy the new hashes into
`packaging/activitywatch/manifest.json` so the shipped app can verify the
download.

## Troubleshooting

- **The checkbox is disabled.** The machine is not Linux, has an unsupported
  CPU architecture, or has no graphical session. Run
  `system-sl --check-activitywatch` for the exact reason.
- **No window events on a wlroots desktop.** Switch windows once, or rerun the
  check (it re-focuses the current window). If the check still fails, the
  compositor does not implement a supported toplevel protocol.
- **GNOME window titles are empty.** Log out and back in once after enabling
  the extension, then rerun the check.
- **Upstream ActivityWatch is also running.** Both write separately; THE
  SYSTEM uses its own port and database and does not touch `~/.local/share/activitywatch`.
- **The unit points at an old AppImage.** Installing, updating or moving the
  AppImage repairs the unit automatically. To repair it by hand, toggle
  ActivityWatch off and on, or run the check.
- **Opening the port shows "ActivityWatch: web UI missing" but the API works.**
  That server binary was built without the bundled `aw-webui`. Update THE
  SYSTEM; the shipped `aw-server-rust` embeds the UI. The runtime copies the
  new binary on the next launch and restarts the tracker, so no reinstall or
  re-login is needed. If it persists, the build is missing Node.js and must be
  rebuilt (see Bundled binaries above).
- **Logs.** `~/.config/system-sl/system-sl-aw.log` contains the supervisor and
  child startup failures. `journalctl --user -u sl-activitywatch.service`
  shows the unit's own output.
