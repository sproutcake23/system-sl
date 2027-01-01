import os
import sys
import shutil
from pathlib import Path

from PySide6.QtCore import QUrl, QEventLoop, QTimer, QtMsgType, qInstallMessageHandler
from PySide6.QtMultimedia import QMediaPlayer, QAudioOutput
from system_sl.utils.json_client import load_data, save_data
from system_sl.utils.paths import get_system_data_path, get_tasks_file_path, get_sounds_dir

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

def get_current_sound() -> str:
    data = load_data(_settings_file())
    sound_setting = data.get("notification_sound", "default.mp3")
    
    # Resolve filename against sounds directory
    sounds_dir = get_sounds_dir()
    resolved = os.path.join(sounds_dir, sound_setting)
    if os.path.exists(resolved):
        return resolved
    
    # Fall back to default.mp3 in sounds dir
    return os.path.join(sounds_dir, "default.mp3")

def play_sound(file_path: str):
    player = _get_player()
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
    return list(dict.fromkeys(dirs))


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
        # Bare filename: resolve against the active sounds directory.
        source = Path(get_sounds_dir()) / source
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
    """Returns a list of available sound files in the sounds directory."""
    initialize_audio()
    sounds = []
    sounds_dir = default_sounds_dir()
    if sounds_dir.exists():
        for f in sounds_dir.glob("*.mp3"):
            sounds.append(str(f))
        for f in sounds_dir.glob("*.wav"):
            sounds.append(str(f))
    return sounds