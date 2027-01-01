"""Notification settings page for the Settings tab."""

import os

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from system_sl.frontend.gui.icons import get_icon
from system_sl.utils.i18n import tr
from system_sl.utils.notification_settings import (
    load_notification_interval_minutes,
    load_notifications_enabled,
    save_notification_interval_minutes,
    save_notifications_enabled,
    MIN_INTERVAL_MINUTES,
    MAX_INTERVAL_MINUTES,
)
from system_sl.utils.audio_manager import (
    SOUND_EXTENSIONS,
    get_current_sound,
    list_available_sounds,
    set_sound_setting,
)
from system_sl.utils.autostart import CrossPlatformAutostart


class NotificationSettingsPage(QWidget):
    """Notification settings: reminders, interval, sound, autostart, and snooze defaults."""

    saved = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._build_ui()
        self._load_settings()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(16)

        # Reminders group
        reminders_group = QGroupBox(tr("Task Reminders"))
        self.reminders_group = reminders_group
        reminders_layout = QFormLayout(reminders_group)
        reminders_layout.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        reminders_layout.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)

        self.enabled_check = QCheckBox(tr("Show task reminder popups while THE SYSTEM is running"))
        self.enabled_check.setToolTip(
            tr("Turn this off to stop reminders without changing login autostart.")
        )
        reminders_layout.addRow("", self.enabled_check)

        self.interval_spin = QSpinBox()
        self.interval_spin.setRange(MIN_INTERVAL_MINUTES, MAX_INTERVAL_MINUTES)
        self.interval_spin.setSuffix(tr(" min"))
        self.interval_spin.setToolTip(
            tr("How often to show the task reminder popup.\n"
               "Tasks with their own remind time (set in Edit Task) use that instead; "
               "snoozed tasks stay silent until their snooze ends.")
        )
        interval_row = QHBoxLayout()
        interval_row.addWidget(QLabel(tr("Remind every")))
        interval_row.addWidget(self.interval_spin)
        interval_row.addStretch(1)
        interval_widget = QWidget()
        interval_widget.setLayout(interval_row)
        reminders_layout.addRow("", interval_widget)

        layout.addWidget(reminders_group)

        # Sound group
        sound_group = QGroupBox(tr("Notification Sound"))
        self.sound_group = sound_group
        sound_layout = QFormLayout(sound_group)
        sound_layout.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)

        self.sound_combo = QComboBox()
        self.sound_combo.setMinimumWidth(200)
        self._populate_sounds()
        sound_layout.addRow(tr("Sound:"), self.sound_combo)

        self.add_sound_btn = QPushButton(tr("Add Custom Sound…"))
        self.add_sound_btn.setIcon(get_icon("add"))
        self.add_sound_btn.setToolTip(
            tr("Pick an audio file to use as a notification sound")
        )
        self.add_sound_btn.clicked.connect(self._add_custom_sound)
        sound_layout.addRow("", self.add_sound_btn)

        self.sound_error_label = QLabel("")
        self.sound_error_label.setWordWrap(True)
        self.sound_error_label.setVisible(False)
        sound_layout.addRow("", self.sound_error_label)

        self.test_sound_btn = QPushButton(tr("Test Sound"))
        self.test_sound_btn.setIcon(get_icon("sound"))
        self.test_sound_btn.setToolTip(tr("Play the selected notification sound"))
        self.test_sound_btn.clicked.connect(self._test_sound)
        sound_layout.addRow("", self.test_sound_btn)

        self.test_notification_btn = QPushButton(tr("Test Notification"))
        self.test_notification_btn.setIcon(get_icon("notifications"))
        self.test_notification_btn.setToolTip(tr("Show the task reminder popup to preview its appearance"))
        self.test_notification_btn.clicked.connect(self._test_notification)
        sound_layout.addRow("", self.test_notification_btn)

        layout.addWidget(sound_group)

        # Autostart group
        autostart_group = QGroupBox(tr("Login Autostart"))
        autostart_layout = QFormLayout(autostart_group)
        autostart_layout.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)

        self.autostart_check = QCheckBox(tr("Launch the background notifier at login"))
        self.autostart_check.setToolTip(
            tr("This is separate from the reminder toggle above: it does not turn "
               "reminders on or off while THE SYSTEM is running.")
        )
        autostart_layout.addRow("", self.autostart_check)

        layout.addWidget(autostart_group)

        # Snooze defaults group
        snooze_group = QGroupBox(tr("Default Snooze Options"))
        snooze_layout = QFormLayout(snooze_group)
        snooze_layout.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)

        self.default_snooze_combo = QComboBox()
        self.default_snooze_combo.addItem(tr("1 hour"), 60)
        self.default_snooze_combo.addItem(tr("2 hours"), 120)
        self.default_snooze_combo.addItem(tr("4 hours"), 240)
        self.default_snooze_combo.addItem(tr("8 hours"), 480)
        self.default_snooze_combo.addItem(tr("Tomorrow"), "tomorrow")
        self.default_snooze_combo.setToolTip(
            tr("Default snooze duration used by the 'Snooze' button in the reminder popup. "
               "You can still pick a custom duration each time.")
        )
        snooze_layout.addRow(tr("Default snooze:"), self.default_snooze_combo)

        layout.addWidget(snooze_group)

        layout.addStretch(1)

        # Connect signals
        self.enabled_check.toggled.connect(self._on_enabled_changed)
        self.interval_spin.valueChanged.connect(self._on_interval_changed)
        self.sound_combo.currentIndexChanged.connect(self._on_sound_changed)
        self.autostart_check.toggled.connect(self._on_autostart_changed)
        self.default_snooze_combo.currentIndexChanged.connect(self._on_default_snooze_changed)

    def _populate_sounds(self):
        sounds = list_available_sounds()
        current = get_current_sound()
        self.sound_combo.blockSignals(True)
        try:
            self.sound_combo.clear()
            for sound in sounds:
                # sound is a full path; show just the filename
                display = os.path.basename(sound)
                self.sound_combo.addItem(display, sound)
            idx = self.sound_combo.findData(current)
            if idx >= 0:
                self.sound_combo.setCurrentIndex(idx)
        finally:
            self.sound_combo.blockSignals(False)

    def _show_sound_error(self, message: str) -> None:
        self.sound_error_label.setText(message)
        self.sound_error_label.setVisible(bool(message))

    def _add_custom_sound(self):
        filters = " ".join(f"*{ext}" for ext in SOUND_EXTENSIONS)
        path, _ = QFileDialog.getOpenFileName(
            self,
            tr("Choose a notification sound"),
            os.path.expanduser("~"),
            f"{tr('Audio files')} ({filters})",
        )
        if not path:
            return
        suffix = os.path.splitext(path)[1].lower()
        if suffix not in SOUND_EXTENSIONS:
            self._show_sound_error(
                tr("Unsupported audio file. Choose one of: {formats}").format(
                    formats=", ".join(SOUND_EXTENSIONS)
                )
            )
            return
        try:
            set_sound_setting(path)
        except (OSError, ValueError) as exc:
            self._show_sound_error(tr("Could not add sound: {error}").format(error=exc))
            return
        self._show_sound_error("")
        self._populate_sounds()
        self.saved.emit()

    def _load_settings(self):
        self.enabled_check.setChecked(load_notifications_enabled())
        self.interval_spin.setValue(load_notification_interval_minutes())
        self.autostart_check.setChecked(CrossPlatformAutostart().is_enabled())
        # Default snooze: persist in QSettings
        from PySide6.QtCore import QSettings
        settings = QSettings("system-sl", "AppConfig")
        default_snooze = settings.value("default_snooze_minutes", 60, type=int)
        idx = self.default_snooze_combo.findData(default_snooze)
        if idx >= 0:
            self.default_snooze_combo.setCurrentIndex(idx)

    def _on_enabled_changed(self, enabled: bool):
        save_notifications_enabled(enabled)
        self.saved.emit()

    def _on_interval_changed(self, minutes: int):
        save_notification_interval_minutes(minutes)
        self.saved.emit()

    def _on_sound_changed(self, index: int):
        sound_path = self.sound_combo.itemData(index)
        if not sound_path:
            return
        set_sound_setting(sound_path)
        self.saved.emit()

    def _on_autostart_changed(self, enabled: bool):
        autostart = CrossPlatformAutostart()
        if enabled:
            autostart.enable()
        else:
            autostart.disable()
        self.saved.emit()

    def _on_default_snooze_changed(self, index: int):
        data = self.default_snooze_combo.currentData()
        from PySide6.QtCore import QSettings
        settings = QSettings("system-sl", "AppConfig")
        if data == "tomorrow":
            settings.setValue("default_snooze_minutes", -1)  # sentinel for tomorrow
        else:
            settings.setValue("default_snooze_minutes", int(data))
        settings.sync()
        self.saved.emit()

    def _test_sound(self):
        from system_sl.utils.audio_manager import play_sound
        play_sound(self.sound_combo.currentData())

    def _test_notification(self):
        from system_sl.utils import notifications_ui
        from PySide6.QtWidgets import QApplication

        # Ensure we have a QApplication
        app = QApplication.instance()
        if app is None:
            app = QApplication([])

        # Use the real SystemNotification class
        window = notifications_ui.SystemNotification()
        # Show sample tasks like the real notifier would
        window.display_message([
            {"id": "test1", "title": "Sample task 1 — Buy groceries"},
            {"id": "test2", "title": "Sample task 2 — Finish report"},
            {"id": "test3", "title": "Sample task 3 — Call mom"},
        ])
        # The window manages its own lifecycle (dismiss/snooze/complete)


def get_default_snooze_minutes() -> int | str:
    """Return the user's default snooze preference: minutes (int) or 'tomorrow' (str)."""
    from PySide6.QtCore import QSettings
    settings = QSettings("system-sl", "AppConfig")
    val = settings.value("default_snooze_minutes", 60, type=int)
    if val == -1:
        return "tomorrow"
    return val
