import os
import sys
import shutil
from pathlib import Path

from PySide6.QtCore import QUrl, QEventLoop, QTimer, QtMsgType, qInstallMessageHandler
from PySide6.QtMultimedia import QMediaPlayer, QAudioOutput, QMediaDevices
from system_sl.utils.json_client import load_data, save_data
from system_sl.utils.paths import get_system_data_path, get_tasks_file_path, get_sounds_dir

# Sounds shipped by older versions that were intentionally removed (game-derived
# or unverified audio). Kept as lowercase filenames for casefold comparisons.
REMOVED_SOUNDS = frozenset({
    "gta_vice_city_police.mp3",
    "gtasa_notification.mp3",
    "death.mp3",
    "perilous_attach.mp3",
    "sekiro_kanji.mp3",
    "gta_san_andreas_menu.mp3",
    "notificaci_n_vice_city.mp3",
    "smb_kick.wav",
})
SOUND_EXTENSIONS = (".mp3", ".wav", ".ogg", ".flac", ".m4a", ".aac")

def _silent_qt_message_handler(mode, context, message):
    if mode in (QtMsgType.QtCriticalMsg, QtMsgType.QtFatalMsg):
        sys.stderr.write(f"{message}\n")
        sys.stderr.flush()


_initialized = False


def default_sounds_dir() -> Path:
    """Return the sounds directory. Resolved on use: it can create folders."""
    return get_sounds_dir()


def _settings_file() -> str:
    return get_tasks_file_path("settings.json")


def __getattr__(name):
    # The old module constants, resolved on first use instead of at import,
    # because resolving them creates the config and sounds folders.
    if name == "DEFAULT_SOUNDS_DIR":
        return default_sounds_dir()
    if name == "SETTINGS_FILE":
        return _settings_file()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _cleanup_removed_sounds() -> None:
    """Delete obsolete bundled cues left in the user's sounds folder.

    ``install_sounds`` used to copy the whole bundle into the user folder, so
    removing the files from the package alone would leave stale copies behind.
    """
    user_sounds_dir = Path(get_tasks_file_path("sounds"))
    user_sounds_dir.mkdir(parents=True, exist_ok=True)
    for name in REMOVED_SOUNDS:
        candidate = user_sounds_dir / name
        if candidate.exists():
            try:
                candidate.unlink()
            except OSError:
                pass
    data = load_data(_settings_file())
    if data.get("notification_sound") in REMOVED_SOUNDS:
        data["notification_sound"] = "default.mp3"
        save_data(_settings_file(), data)


def initialize_audio() -> None:
    """Apply process-wide audio settings once, not at import time."""
    global _initialized
    if _initialized:
        return
    # Force Qt Multimedia to be quiet before it loads; keep critical/fatal
    # messages so a platform-plugin failure still explains itself.
    os.environ["AV_LOG_LEVEL"] = "quiet"
    os.environ["QT_LOGGING_RULES"] = "*=false"
    qInstallMessageHandler(_silent_qt_message_handler)
    os.makedirs(default_sounds_dir(), exist_ok=True)
    _cleanup_removed_sounds()
    _initialized = True

# The bundled notification cue is default.mp3. There is no default.wav, so the
# old fallback pointed at a file that never existed and every notification
# that fell through to it was silently mute.

_player = None
_audio_output = None

def _get_player():
    global _player, _audio_output
    initialize_audio()
    if _player is None:
        _player = QMediaPlayer()
        _audio_output = QAudioOutput()
        _audio_output.setVolume(1.0)
        _player.setAudioOutput(_audio_output)
    return _player


def _route_to_default_output() -> None:
    """Point the shared audio output at the current system default device."""
    if _audio_output is None:
        return
    try:
        device = QMediaDevices.defaultAudioOutput()
    except Exception:
        return
    if device is None or (hasattr(device, "isNull") and device.isNull()):
        return
    try:
        _audio_output.setDevice(device)
    except Exception:
        return


def get_current_sound() -> str:
    data = load_data(_settings_file())
    sound_setting = data.get("notification_sound", "default.mp3")

    resolved = _resolve_sound_path(sound_setting)
    if resolved is not None:
        return str(resolved)

    # Fall back to default.mp3 in any known sounds directory.
    resolved = _resolve_sound_path("default.mp3")
    if resolved is not None:
        return str(resolved)
    return os.path.join(get_sounds_dir(), "default.mp3")


def _resolve_sound_path(name: str) -> Path | None:
    """Resolve a stored sound filename across user, system and bundled dirs."""
    if not name:
        return None
    candidate = Path(name)
    if candidate.name.casefold() in REMOVED_SOUNDS:
        return None
    if candidate.is_absolute():
        return candidate if candidate.exists() else None
    for directory in _known_sounds_dirs():
        path = directory / candidate
        if path.exists():
            return path
    return None


def play_sound(file_path: str):
    player = _get_player()
    _route_to_default_output()
    player.setSource(QUrl.fromLocalFile(file_path))
    player.play()

def check_audio_duration(file_path: str) -> int:
    player = _get_player()
    player.setSource(QUrl.fromLocalFile(file_path))

    # Wait for the file to load so we can get the duration
    loop = QEventLoop()
    def on_status_changed(status):
        if status in (QMediaPlayer.MediaStatus.LoadedMedia, QMediaPlayer.MediaStatus.InvalidMedia):
            loop.quit()

    player.mediaStatusChanged.connect(on_status_changed)
    QTimer.singleShot(1500, loop.quit)
    loop.exec()
    player.mediaStatusChanged.disconnect(on_status_changed)

    return player.duration()

def _known_sounds_dirs() -> list[Path]:
    """All directories that can legitimately hold a selectable sound."""
    dirs: list[Path] = [Path(get_tasks_file_path("sounds")), Path(get_sounds_dir())]
    system_data = get_system_data_path()
    if system_data:
        dirs.append(system_data / "sounds")
    if getattr(sys, "frozen", False):
        bundle_dir = Path(sys._MEIPASS)
        dirs.extend((
            bundle_dir / "_internal" / "assets" / "sounds",
            bundle_dir / "assets" / "sounds",
            bundle_dir / "system_sl" / "assets" / "sounds",
        ))
    else:
        dirs.append(Path(__file__).parent.parent / "assets" / "sounds")
    # Deduplicate while preserving order.
    deduped: list[Path] = []
    seen: set[str] = set()
    for directory in dirs:
        try:
            key = str(directory.resolve())
        except OSError:
            key = str(directory)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(directory)
    return deduped


def set_sound_setting(file_path: str):
    """Save a notification sound using a portable filename.

    Sounds already living in a known sounds directory (active, user, system or
    bundled) are stored by filename without copying or renaming. External files
    are copied into the writable user sounds directory first.
    """
    data = load_data(_settings_file())
    user_sounds_dir = Path(get_tasks_file_path("sounds"))
    user_sounds_dir.mkdir(parents=True, exist_ok=True)

    source = Path(file_path)
    if not source.is_absolute() and not source.parent.name:
        # Bare filename: resolve against the known sounds directories.
        resolved = _resolve_sound_path(source.name)
        source = resolved or (Path(get_sounds_dir()) / source)
    source = source.resolve()
    filename = source.name

    known_dirs = [d.resolve() for d in _known_sounds_dirs()]
    if any(source.is_relative_to(d) for d in known_dirs):
        # Already installed in a known sounds directory; keep its name as-is.
        data["notification_sound"] = filename
    else:
        # External custom sound: copy into the writable user sounds directory.
        dest = user_sounds_dir / filename
        counter = 1
        stem = dest.stem
        suffix = dest.suffix
        while dest.exists():
            dest = user_sounds_dir / f"{stem}_{counter}{suffix}"
            counter += 1
            filename = dest.name
        shutil.copy2(source, dest)
        data["notification_sound"] = filename

    save_data(_settings_file(), data)


def list_available_sounds() -> list[str]:
    """Return every selectable sound, user customs first then bundled/system ones."""
    initialize_audio()
    sounds: list[str] = []
    seen: set[str] = set()
    for sounds_dir in _known_sounds_dirs():
        if not sounds_dir.exists():
            continue
        files = sorted(
            (
                path
                for path in sounds_dir.iterdir()
                if path.is_file() and path.suffix.lower() in SOUND_EXTENSIONS
            ),
            key=lambda path: path.name.casefold(),
        )
        for path in files:
            name = path.name.casefold()
            if name in REMOVED_SOUNDS or name in seen:
                continue
            seen.add(name)
            sounds.append(str(path))
    return sounds
