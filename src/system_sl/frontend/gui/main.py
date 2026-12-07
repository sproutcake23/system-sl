import logging
import json
import os
import sys
import threading
from pathlib import Path


from system_sl.frontend.gui.desktop_entry import install_desktop_entry
from PySide6.QtCore import QSize, QTimer, QSettings, Qt, QObject, Signal
from PySide6.QtGui import QAction, QColor, QFont, QIcon, QKeySequence, QPainter, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QMainWindow,
    QWidget,
    QPushButton,
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QVBoxLayout,
    QLabel,
    QMessageBox,
    QFileDialog,
    QSizePolicy,
    QSplashScreen,
    QSystemTrayIcon,
    QMenu,
)
from system_sl.frontend.gui.popup_windows import (
    GoalRemindersDialog,
    GoalsManagerWindow,
    TasksWindow,
)
from system_sl.frontend.gui.data_issue_reporter import DataIssueMonitor
from system_sl.frontend.gui.settings_window import AppSettingsDialog
from system_sl.frontend.gui.theme import THEME_MODE_LABELS, THEME_MODES
from system_sl.frontend.gui.theme_manager import get_theme_manager
from system_sl.frontend.gui.icons import get_icon, initialize_icons
from system_sl import __version__
from system_sl.utils import (
    CrossPlatformAutostart,
    SystemNotification,
    GoogleSyncError,
    get_tasks_file_path,
    secure_storage,
)
from system_sl.core import GoogleSyncEngine, TasksProvider
from system_sl.intel import get_intel_service
from system_sl.core.goals import get_due_reminders, load_goals
from system_sl.services import BackgroundServiceController, DailyIntelScheduler
from system_sl.utils.audio_manager import (
    play_sound,
    set_sound_setting,
    default_sounds_dir,
)
from system_sl.utils.autostart_migration import initialize_application_autostart
from system_sl.utils.worker_threads import new_worker_thread, shutdown_workers
from system_sl.utils.notification_settings import (
    load_notifications_enabled,
    save_notifications_enabled,
)
from system_sl.utils.i18n import tr
from system_sl.utils.auto_updater import (
    UpdateCheckThread,
    apply_pending_update,
    load_auto_update_preference,
    save_auto_update_preference,
)

logger = logging.getLogger(__name__)


class _ModelWarmupWorker(QObject):
    """Loads the shared embedding model off the GUI thread at startup.

    The first ranking pass or task add otherwise pays the load (and, on a cold
    cache, the HuggingFace download) while the window looks frozen.
    """

    finished = Signal()
    failed = Signal(str)

    def run(self) -> None:
        try:
            from system_sl.core.vector_converter import get_shared_model

            get_shared_model()
        except Exception as exc:  # noqa: BLE001 - startup must never crash here
            logger.warning("Embedding model warm-up failed: %s", exc)
            self.failed.emit(str(exc))
        else:
            self.finished.emit()


def _splash_pixmap() -> QPixmap:
    """Return the app icon for the splash, or a null pixmap when it is absent."""
    candidates = [Path(__file__).resolve().parents[2] / "assets" / "system-sl.png"]
    bundle_root = getattr(sys, "_MEIPASS", None)
    if bundle_root:
        candidates.insert(0, Path(bundle_root) / "assets" / "system-sl.png")
        candidates.insert(
            1, Path(bundle_root) / "_internal" / "assets" / "system-sl.png"
        )
    for path in candidates:
        pixmap = QPixmap(str(path))
        if not pixmap.isNull():
            return pixmap
    return QPixmap()


def _make_splash() -> QSplashScreen | None:
    """Build the startup splash, or return None when it cannot be shown."""
    if os.environ.get("QT_QPA_PLATFORM", "").startswith("offscreen"):
        return None
    pixmap = _splash_pixmap()
    if pixmap.isNull():
        return None
    splash = QSplashScreen(
        pixmap.scaledToWidth(360, Qt.TransformationMode.SmoothTransformation)
    )
    splash.showMessage(
        "Starting System-SL…",
        Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignHCenter,
        QColor("white"),
    )
    return splash


class _GoogleSyncWorker(QObject):
    """Runs the Google Tasks sync off the UI thread, since sign-in can wait on the browser."""

    finished = Signal(int, int)
    failed = Signal(str)

    def __init__(self, cancel_event: threading.Event):
        super().__init__()
        self.cancel_event = cancel_event

    def run(self):
        from system_sl.utils.google_api import GoogleSyncCancelled

        try:
            engine = GoogleSyncEngine(cancel_event=self.cancel_event)
            imported, skipped = engine.execute_sync(TasksProvider(engine.client))
            self.finished.emit(imported, skipped)
        except GoogleSyncCancelled:
            # Shutdown or a deliberate cancel: no error dialog.
            return
        except GoogleSyncError as e:
            self.failed.emit(str(e))
        except Exception as e:
            self.failed.emit(f"{type(e).__name__}: {e}")


SIDEBAR_BUTTON_SIZE = 34
SIDEBAR_RAIL_RIGHT_MARGIN = 4
# Top and bottom match the chat panel, lining the toggle and the Settings button
# up with its header and input rows.
SIDEBAR_VERTICAL_MARGIN = 9
SIDEBAR_SPACING = 10
SETTINGS_SECTION_GAP = 12
UNCONSTRAINED_WIDTH = 16777215  # QWIDGETSIZE_MAX


class _ClickableLabel(QLabel):
    clicked = Signal()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Main Menu")
        self.setMinimumSize(QSize(700, 400))

        # Apply the saved theme before any widget is built, so every window,
        # dialog and notification starts in the right palette.
        self.settings = QSettings("system-sl", "AppConfig")
        self.theme_manager = get_theme_manager()
        self.theme_manager.start()
        self._theme_status_text = self.theme_manager.status_message

        self.autostart = CrossPlatformAutostart()
        self.notifier_view = None
        self.notifier_controller = None
        self.tasks_window = None
        self.intel_window = None
        self.intel_scheduler = None
        self.intel_service = get_intel_service()
        self.goals_window = None
        self._reminders_dialog = None
        self.update_thread = None
        self._sync_thread = None
        self._sync_worker = None
        self._sync_cancel = threading.Event()
        self._allow_exit = False
        self._shutting_down = False
        self.close_to_tray_enabled = self.settings.value(
            "close_to_tray", False, type=bool
        )
        self.sidebar_collapsed = self.settings.value(
            "sidebar_collapsed", False, type=bool
        )
        self.tray_icon = None
        self._setup_tray_icon()
        # Register callback for secure-storage fallback warning (shows tray toast).
        secure_storage.register_fallback_warning_callback(self._show_fallback_warning)
        self.theme_manager.themeChanged.connect(self._on_theme_changed)
        self.theme_manager.statusChanged.connect(self._on_theme_status)

        main_container = QWidget()
        self.setCentralWidget(main_container)
        layout = QHBoxLayout(main_container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # left box (collapsible sidebar)
        self._sidebar = QWidget()
        self._sidebar_layout = QVBoxLayout(self._sidebar)
        left_layout = self._sidebar_layout
        left_layout.setSpacing(SIDEBAR_SPACING)

        self.sidebar_toggle = QPushButton()
        self.sidebar_toggle.setObjectName("sidebarToggle")
        self.sidebar_toggle.setFixedSize(SIDEBAR_BUTTON_SIZE, SIDEBAR_BUTTON_SIZE)
        self.sidebar_toggle.setCursor(Qt.PointingHandCursor)
        self.sidebar_toggle.clicked.connect(self._toggle_sidebar)
        left_layout.addWidget(self.sidebar_toggle, alignment=Qt.AlignmentFlag.AlignLeft)

        QShortcut(QKeySequence("Ctrl+Shift+S"), self, activated=self._toggle_sidebar)

        self.task_button = QPushButton("Tasks")
        self.task_button.setIcon(get_icon("tasks"))
        self.task_button.clicked.connect(self.open_tasks_window)

        self.intel_button = QPushButton("Daily Intel")
        self.intel_button.setIcon(get_icon("intel"))
        self.intel_button.clicked.connect(self.open_intel_window)

        self.goals_button = QPushButton("Goals")
        self.goals_button.setIcon(get_icon("goals"))
        self.goals_button.clicked.connect(self.open_goals_window)

        self.google_button = QPushButton("Google")
        self.google_button.setIcon(get_icon("google"))
        self.google_button.clicked.connect(self.sync_google_tasks)

        self.settings_button = QPushButton("Settings")
        self.settings_button.setIcon(get_icon("settings"))
        self.settings_button.clicked.connect(lambda: self.open_settings())

        # These stay visible in the collapsed rail, reduced to their icons.
        self._sidebar_labels = {}
        for btn in (
            self.task_button,
            self.intel_button,
            self.goals_button,
            self.google_button,
            self.settings_button,
        ):
            btn.setFixedHeight(SIDEBAR_BUTTON_SIZE)
            btn.setCursor(Qt.PointingHandCursor)
            self._sidebar_labels[btn] = btn.text()
            btn.setAccessibleName(btn.text())

        left_layout.addWidget(self.task_button)
        left_layout.addWidget(self.intel_button)
        left_layout.addWidget(self.goals_button)
        left_layout.addWidget(self.google_button)

        # Google sign-in only works for accounts allowed on the OAuth client,
        # so the sync button stays hidden until the player opts in.
        # Set after addWidget: re-parenting resets visibility to hidden.
        self.google_button.setVisible(
            self.settings.value("google_sync_enabled", False, type=bool)
        )

        # Atomic goals hint
        self.profile_hint = _ClickableLabel(
            "No atomic goals yet — tasks are ranked by urgency & weight. "
            "<u>Add goals</u>"
        )
        self.profile_hint.setTextFormat(Qt.TextFormat.RichText)
        self.profile_hint.setCursor(Qt.PointingHandCursor)
        self.profile_hint.setWordWrap(True)
        self.profile_hint.setObjectName("profileHint")
        # A wrapped label in a QVBoxLayout otherwise expands to absorb all
        # spare vertical space and stretches the whole column.
        self.profile_hint.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum
        )
        self.profile_hint.setAlignment(
            Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft
        )
        self.profile_hint.clicked.connect(self.open_goals_window)
        left_layout.addWidget(self.profile_hint)
        self._goals_missing = not load_goals()

        # Feedback for the startup model load. The warm-up itself starts from
        # main(), so constructing MainWindow (as the tests do) never loads the
        # model or touches the network.
        self.model_status = QLabel()
        self.model_status.setObjectName("modelStatus")
        self.model_status.setWordWrap(True)
        # A wrapped label in a QVBoxLayout would otherwise absorb spare height.
        self.model_status.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum
        )
        left_layout.addWidget(self.model_status)
        self.model_status.hide()
        self._model_thread = None
        self._model_worker = None

        left_layout.addStretch(1)
        left_layout.addWidget(self.settings_button)

        # right box — chatbot panel
        from system_sl.frontend.gui.chat_panel import ChatPanel
        self.chat_panel = ChatPanel(self)
        # A child widget gets no closeEvent when the app quits, so the panel
        # is told explicitly: it ends a running reply and saves its outcome.
        QApplication.instance().aboutToQuit.connect(self.chat_panel.shutdown)
        self.chat_panel.settings_requested.connect(
            lambda: self.open_settings(AppSettingsDialog.LLM_TAB)
        )

        layout.addWidget(self._sidebar, stretch=1)
        layout.addWidget(self.chat_panel, stretch=3)
        self._main_layout = layout

        self._general_settings_page = self._build_general_settings_page()
        self._settings_window = None

        self._apply_sidebar_state()

        # Daily Intel prepares at most one briefing per local day. The timer
        # lives in the GUI process, so a long-running session rolls over to a
        # new day without needing a restart.
        self.intel_scheduler = DailyIntelScheduler(self.intel_service, self)
        self.intel_scheduler.briefingReady.connect(self._on_intel_briefing_ready)
        QTimer.singleShot(10000, self.intel_scheduler.check)

        # The reminder used to start unconditionally, so merely opening the
        # app produced a popup even with autostart off. Start it only when the
        # user asked for reminders, and never fire at launch: the hourly timer
        # owns the schedule. (--bg still notifies immediately; that run exists
        # to deliver the login reminder.)
        if self.notifications_check.isChecked():
            self._start_notifier(notify_now=False)

        # Data-file problems (a damaged config or chat history, say) are
        # queued wherever they are found. Only the Tasks window used to drain
        # that queue, after a ranking pass, so most went unmentioned. Check it
        # here too, on the GUI thread, and explain each one non-modally.
        self._data_issue_monitor = DataIssueMonitor(self)

        # Worker threads (ranking, reminders) must be finished before Python
        # tears the windows down, or a live QThread is destroyed and the
        # process aborts.
        QApplication.instance().aboutToQuit.connect(self._shutdown_for_quit)
        QTimer.singleShot(0, self.check_startup_reminders)

    def _build_general_settings_page(self) -> QWidget:
        """Build the Settings window's General tab."""
        self.notifications_check = QCheckBox("Notifications")
        self.notifications_check.setChecked(load_notifications_enabled())
        self.notifications_check.setToolTip(
            "Show the hourly task reminder while THE SYSTEM is running.\n"
            "Turn this off to stop reminders without changing login autostart."
        )
        self.notifications_check.toggled.connect(self._toggle_notifications)

        self.check_box = QCheckBox("Notification AutoStart")
        self.check_box.setChecked(self.autostart.is_enabled())
        self.check_box.setToolTip(
            "Launch the hourly notifier at login.\n"
            "This is separate from the Notifications option: it does not turn "
            "reminders on or off while THE SYSTEM is running."
        )
        self.check_box.clicked.connect(self.notification_autostart)

        self.sound_button = QPushButton("Notification Sound")
        self.sound_button.setIcon(get_icon("sound"))
        self.sound_button.clicked.connect(self.change_notification_sound)

        # Theme picker: System, Light, Dark or Dynamic.
        self.theme_combo = QComboBox()
        self.theme_combo.setMinimumWidth(170)
        self.theme_combo.setCursor(Qt.PointingHandCursor)
        for mode in THEME_MODES:
            self.theme_combo.addItem(THEME_MODE_LABELS[mode], mode)
        self.theme_combo.setToolTip(
            "System follows your operating system's light/dark setting.\n"
            "Dark is a darker, near-black palette.\n"
            "Dynamic derives the palette from your wallpaper with wallust."
        )
        current_mode = self.theme_manager.mode
        index = self.theme_combo.findData(current_mode)
        if index >= 0:
            self.theme_combo.setCurrentIndex(index)
        self.theme_combo.currentIndexChanged.connect(self._on_theme_combo_changed)

        self.theme_status = QLabel("")
        self.theme_status.setObjectName("themeStatus")
        self.theme_status.setWordWrap(True)
        self.theme_status.setText(self._theme_status_text)
        self.theme_status.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        self.theme_status.setVisible(bool(self._theme_status_text))

        from system_sl.frontend.gui.theme_preview import ThemePreview

        self.theme_preview = ThemePreview(
            self.theme_manager, button_height=SIDEBAR_BUTTON_SIZE
        )

        self.profile_button = QPushButton("Manage Goals")
        self.profile_button.setIcon(get_icon("goals"))
        self.profile_button.clicked.connect(self._edit_goals_from_settings)

        self.close_to_tray_toggle = QCheckBox("Close to System Tray")
        self.close_to_tray_toggle.setChecked(self.close_to_tray_enabled)
        self.close_to_tray_toggle.setEnabled(self.tray_icon is not None)
        if self.tray_icon is None:
            self.close_to_tray_toggle.setToolTip(
                "System tray is not available in this desktop session."
            )
        self.close_to_tray_toggle.toggled.connect(self._toggle_close_to_tray)

        self.google_sync_toggle = QCheckBox("Google Tasks Sync")
        self.google_sync_toggle.setChecked(
            self.settings.value("google_sync_enabled", False, type=bool)
        )
        self.google_sync_toggle.setToolTip(
            "Show the Google button to import Google Tasks as quests.\n"
            "Sign-in currently works only for Google accounts added as "
            "test users on the app's Google OAuth client."
        )
        self.google_sync_toggle.toggled.connect(self._toggle_google_sync)

        self.auto_update_check = QCheckBox("Auto Update")
        self.auto_update_check.setChecked(load_auto_update_preference())
        self.auto_update_check.clicked.connect(self._toggle_auto_update)

        self.install_desktop_btn = QPushButton("Install App")
        self.install_desktop_btn.setIcon(get_icon("install"))
        self.install_desktop_btn.clicked.connect(self.install_desktop_shortcut)

        self.about_button = QPushButton("About")
        self.about_button.setIcon(get_icon("info"))
        self.about_button.clicked.connect(self.show_about_dialog)

        self.reset_settings_btn = QPushButton(tr("Reset Settings"))
        self.reset_settings_btn.setIcon(get_icon("refresh"))
        self.reset_settings_btn.clicked.connect(self._reset_all_settings)

        self.intel_enabled_check = QCheckBox("Daily Intel")
        self.intel_enabled_check.setToolTip(
            "Build a daily briefing from trusted technology and industry feeds.\n"
            "Works without a persona or active quests."
        )
        self.intel_enabled_check.setChecked(
            bool(self.intel_service.get_config().get("enabled", False))
        )
        self.intel_enabled_check.toggled.connect(self._toggle_daily_intel)

        self.intel_open_button = QPushButton("Open Daily Intel")
        self.intel_open_button.setIcon(get_icon("intel"))
        self.intel_open_button.clicked.connect(self.open_intel_window)

        self.intel_preferences_button = QPushButton("Daily Intel Sources && Topics")
        self.intel_preferences_button.setIcon(get_icon("settings"))
        self.intel_preferences_button.clicked.connect(self._open_intel_preferences)

        self.intel_reset_button = QPushButton("Reset News Preferences")
        self.intel_reset_button.setIcon(get_icon("remove_task"))
        self.intel_reset_button.clicked.connect(self._reset_news_preferences)

        page = QWidget()
        page_layout = QVBoxLayout(page)
        page_layout.setSpacing(SIDEBAR_SPACING)

        sections = (
            ("Notifications", (self.notifications_check, self.check_box, self.sound_button)),
            ("Appearance", (self.theme_combo, self.theme_preview, self.theme_status)),
            (
                "Daily Intel",
                (
                    self.intel_enabled_check,
                    self.intel_open_button,
                    self.intel_preferences_button,
                    self.intel_reset_button,
                ),
            ),
            ("Player", (self.profile_button,)),
            (
                "App",
                (
                    self.close_to_tray_toggle,
                    self.auto_update_check,
                    self.google_sync_toggle,
                    self.install_desktop_btn,
                    self.about_button,
                    self.reset_settings_btn,
                ),
            ),
        )
        for index, (title, widgets) in enumerate(sections):
            if index:
                page_layout.addSpacing(SETTINGS_SECTION_GAP)
            heading = QLabel(title)
            heading.setObjectName("settingsHeading")
            page_layout.addWidget(heading)
            for widget in widgets:
                if isinstance(widget, QPushButton):
                    widget.setFixedHeight(SIDEBAR_BUTTON_SIZE)
                    widget.setCursor(Qt.PointingHandCursor)
                page_layout.addWidget(widget, alignment=Qt.AlignmentFlag.AlignLeft)
        page_layout.addStretch(1)

        # Installing only works from an AppImage; elsewhere it can only fail.
        # Set after addWidget: re-parenting resets visibility to hidden.
        self.install_desktop_btn.setVisible(bool(os.environ.get("APPIMAGE")))

        return page

    def _reset_all_settings(self) -> None:
        """Clear QSettings, JSON settings and stored secrets, after asking."""
        answer = QMessageBox.question(
            self,
            tr("Reset all settings?"),
            tr(
                "This clears the app's settings, chat configuration and stored "
                "API keys, and forgets the notification sound. Tasks and chat "
                "history are not deleted. Continue?"
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        # QSettings (theme, tray, sync toggle, window state).
        self.settings.clear()

        # JSON settings written by the chat and notification code. A staged
        # AppImage update is recorded in settings.json too; that is app state,
        # not a preference, so it survives the reset.
        settings_path = Path(get_tasks_file_path("settings.json"))
        try:
            staged = json.loads(settings_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            staged = {}
        staged = {
            k: v for k, v in (staged if isinstance(staged, dict) else {}).items()
            if k.startswith("pending_appimage_")
        }
        for name in ("llm_config.json", "settings.json"):
            try:
                Path(get_tasks_file_path(name)).unlink(missing_ok=True)
            except OSError:
                logger.warning("could not remove %s", name, exc_info=True)
        if staged:
            try:
                settings_path.write_text(json.dumps(staged, indent=2), encoding="utf-8")
            except OSError:
                logger.warning("could not keep the staged update", exc_info=True)

        # Secrets stored in the keyring / encrypted fallback.
        for secret in (
            secure_storage.SECRET_LLM_API_KEY,
            secure_storage.SECRET_GOOGLE_TOKEN,
        ):
            try:
                secure_storage.delete_secret(secret)
            except Exception:
                logger.warning("could not clear %s", secret, exc_info=True)

        # Reflect the defaults without pretending a restart already happened.
        self.notifications_check.setChecked(load_notifications_enabled())
        self.auto_update_check.setChecked(load_auto_update_preference())
        self.google_sync_toggle.setChecked(False)
        self.close_to_tray_enabled = False
        self.close_to_tray_toggle.setChecked(False)
        QMessageBox.information(
            self,
            tr("Settings reset"),
            tr(
                "Settings are back to their defaults. Restart the app to apply "
                "the theme and chat provider changes."
            ),
        )

    def open_settings(self, tab: int = AppSettingsDialog.GENERAL_TAB) -> None:
        if self._settings_window is None:
            self._settings_window = AppSettingsDialog(self._general_settings_page, self)
            self._settings_window.llm_saved.connect(self.chat_panel.reload_llm_settings)
            self.chat_panel.busy_changed.connect(
                lambda busy: self._settings_window.set_llm_available(not busy)
            )
        self._settings_window.set_llm_available(not self.chat_panel.is_busy())
        self._settings_window.show_tab(tab)

    def _edit_goals_from_settings(self) -> None:
        # Settings is application-modal, so it has to close for Goals Manager to be usable.
        self._settings_window.accept()
        self.open_goals_window()

    def _toggle_sidebar(self) -> None:
        self.sidebar_collapsed = not self.sidebar_collapsed
        self.settings.setValue("sidebar_collapsed", self.sidebar_collapsed)
        self.settings.sync()
        self._apply_sidebar_state()

    def _apply_sidebar_state(self) -> None:
        """Show the full sidebar, or shrink it to a rail of icon buttons."""
        collapsed = self.sidebar_collapsed
        self._update_profile_hint()

        for button, label in self._sidebar_labels.items():
            self._set_sidebar_button_label(button, label)
            # The theme's horizontal padding leaves no room for a rail icon.
            button.setStyleSheet("padding: 0px;" if collapsed else "")

        if collapsed:
            # The chat panel's own padding also separates the icons from its
            # content, so match it on the left to keep the gaps either side even.
            left_margin = (
                SIDEBAR_RAIL_RIGHT_MARGIN
                + self.chat_panel.layout().contentsMargins().left()
            )
            self._sidebar_layout.setContentsMargins(
                left_margin,
                SIDEBAR_VERTICAL_MARGIN,
                SIDEBAR_RAIL_RIGHT_MARGIN,
                SIDEBAR_VERTICAL_MARGIN,
            )
            self._sidebar.setFixedWidth(
                left_margin + SIDEBAR_BUTTON_SIZE + SIDEBAR_RAIL_RIGHT_MARGIN
            )
            self._main_layout.setStretch(0, 0)
            self._main_layout.setStretch(1, 1)
        else:
            self._sidebar_layout.setContentsMargins(
                16, SIDEBAR_VERTICAL_MARGIN, 12, SIDEBAR_VERTICAL_MARGIN
            )
            self._sidebar.setMinimumWidth(0)
            self._sidebar.setMaximumWidth(UNCONSTRAINED_WIDTH)
            self._main_layout.setStretch(0, 1)
            self._main_layout.setStretch(1, 3)


        action = "Expand" if collapsed else "Collapse"
        self.sidebar_toggle.setIcon(
            get_icon("sidebar_expand" if collapsed else "sidebar_collapse")
        )
        self.sidebar_toggle.setToolTip(f"{action} sidebar (Ctrl+Shift+S)")
        self.sidebar_toggle.setAccessibleName(f"{action} sidebar")

    def _show_model_status(self, text: str) -> None:
        """Set the warm-up message, keeping it out of the collapsed rail."""
        self.model_status.setText(text)
        self.model_status.setVisible(bool(text) and not self.sidebar_collapsed)

    def start_model_warmup(self) -> None:
        """Load the embedding model in the background, with visible status."""
        if self._model_thread is not None:
            return
        self._show_model_status("Loading embedding model…")
        self._model_worker = _ModelWarmupWorker()
        self._model_thread = new_worker_thread(self._model_worker)
        self._model_worker.finished.connect(self._on_model_ready)
        self._model_worker.failed.connect(self._on_model_failed)
        self._model_thread.start()

    def _on_model_ready(self) -> None:
        self._show_model_status("Embedding model ready")
        QTimer.singleShot(4000, lambda: self._show_model_status(""))

    def _on_model_failed(self, message: str) -> None:
        logger.warning("Embedding model unavailable: %s", message)
        self._show_model_status("Embedding model unavailable — tasks stay unranked")

    def _update_profile_hint(self) -> None:
        self.profile_hint.setVisible(self._goals_missing and not self.sidebar_collapsed)
        self.model_status.setVisible(
            bool(self.model_status.text()) and not self.sidebar_collapsed
        )

    def _set_sidebar_button_label(self, button: QPushButton, label: str) -> None:
        """Record a button's label; the collapsed rail shows it as a tooltip."""
        self._sidebar_labels[button] = label
        button.setText("" if self.sidebar_collapsed else label)
        button.setToolTip(label if self.sidebar_collapsed else "")

    def _tray_pixmap(self, tokens: dict) -> QPixmap:
        """Draw the tray mark with Qt so frozen builds need no SVG plugin."""
        pixmap = QPixmap(64, 64)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        background = QColor(tokens.get("sys_color_surface_raised", "#0e1626"))
        accent = QColor(tokens.get("sys_color_primary", "#00d9ff"))
        painter.setBrush(background)
        painter.setPen(accent)
        painter.drawEllipse(3, 3, 58, 58)
        painter.setPen(accent)
        painter.setFont(QFont("Arial", 19, QFont.Weight.Bold))
        painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, "SL")
        painter.end()
        return pixmap

    def _on_theme_changed(self, tokens: dict) -> None:
        """Recolour the tray and any open subwindows when the palette changes."""
        if self.tray_icon is not None:
            self.tray_icon.setIcon(QIcon(self._tray_pixmap(tokens)))
        chat = getattr(self, "chat_panel", None)
        if chat is not None:
            chat.refresh_theme(tokens)
        if self.intel_window is not None:
            self.intel_window.refresh_theme(tokens)
        if self.goals_window is not None:
            self.goals_window.refresh_theme(tokens)

    def _on_theme_status(self, message: str) -> None:
        self._theme_status_text = message
        status = getattr(self, "theme_status", None)
        if status is not None:
            status.setText(message)
            status.setVisible(bool(message))

    def _setup_tray_icon(self):
        """Create the tray menu used to restore or fully exit the app."""
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return

        self.tray_icon = QSystemTrayIcon(self._tray_pixmap(self.theme_manager.tokens), self)
        self.tray_icon.setToolTip("THE SYSTEM")
        menu = QMenu()
        show_action = QAction("Open THE SYSTEM", self)
        show_action.triggered.connect(self._restore_from_tray)
        exit_action = QAction("Exit", self)
        exit_action.triggered.connect(self._exit_from_tray)
        menu.addAction(show_action)
        menu.addSeparator()
        menu.addAction(exit_action)
        self.tray_icon.setContextMenu(menu)
        self.tray_icon.activated.connect(self._on_tray_activated)
        self.tray_icon.show()

    def _toggle_close_to_tray(self, enabled):
        self.close_to_tray_enabled = enabled
        self.settings.setValue("close_to_tray", enabled)
        self.settings.sync()

    def _toggle_google_sync(self, enabled):
        self.settings.setValue("google_sync_enabled", enabled)
        self.google_button.setVisible(enabled)

    def _restore_from_tray(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _shutdown_intel(self) -> None:
        if self.intel_scheduler is not None:
            self.intel_scheduler.stop()
        if self.intel_window is not None:
            self.intel_window.shutdown()

    def _exit_from_tray(self):
        self._allow_exit = True
        self._shutdown_intel()
        self.tray_icon.hide()
        QApplication.instance().quit()

    def _on_tray_activated(self, reason):
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self._restore_from_tray()

    def _show_fallback_warning(self) -> None:
        """Show a tray notification when secure-storage fallback is activated."""
        if self.tray_icon is not None:
            self.tray_icon.showMessage(
                "THE SYSTEM — Security Notice",
                "Secrets stored in fallback encryption (machine-id based). "
                "Install gnome-keyring/kwallet for real security.",
                QSystemTrayIcon.MessageIcon.Warning,
                10000,  # 10 seconds
            )

    def closeEvent(self, event):
        if (
            not self._allow_exit
            and self.tray_icon is not None
            and self.close_to_tray_enabled
        ):
            self.hide()
            event.ignore()
            return
        event.accept()
        if not self._allow_exit:
            self._shutdown_intel()
            # The app disables Qt's last-window auto-quit to support tray mode,
            # so explicitly quit when the user has opted out of tray behavior.
            QTimer.singleShot(0, QApplication.instance().quit)

    def _shutdown_for_quit(self) -> None:
        """Stop background work so nothing outlives the application."""
        self._shutting_down = True
        self._data_issue_monitor.stop()
        # Hide first: any remaining wait for a ranking pass then happens with
        # no window on screen instead of as a frozen one.
        if self._reminders_dialog is not None:
            self._reminders_dialog.close()
        if self.goals_window is not None:
            self.goals_window.hide()
        if self.tasks_window is not None:
            self.tasks_window.shutdown()
            self.tasks_window.hide()
        self.hide()
        self._stop_notifier()
        # Cancel a sign-in waiting on the browser before waiting for workers.
        self._sync_cancel.set()
        shutdown_workers()
        # The SQLite checkpointer is process-wide and shared with the chat
        # worker; close it only once that worker has stopped. If the reply
        # outlived ChatPanel.shutdown's bounded wait, leave it open: process
        # exit closes the connection, and closing it now would make the
        # still-running worker fail on a closed database.
        from system_sl.chatbot.memory import close_checkpointer

        if self.chat_panel.worker_stopped():
            close_checkpointer()

    def open_tasks_window(self):
        if self.tasks_window is None:
            self.tasks_window = TasksWindow()
        self.tasks_window.show()
        self.tasks_window.raise_()
        self.tasks_window.activateWindow()

    def open_goals_window(self):
        """Open the atomic Goals Manager window."""
        if self.goals_window is None:
            self.goals_window = GoalsManagerWindow()
            self.goals_window.goals_changed.connect(self._on_goals_changed)
        self.goals_window.show()
        self.goals_window.raise_()
        self.goals_window.activateWindow()

    def _on_goals_changed(self) -> None:
        self._goals_missing = not load_goals()
        self._update_profile_hint()
        if self.tasks_window is not None:
            self.tasks_window._refresh_list()

    def check_startup_reminders(self, *, today=None):
        """Show due STALLED / EMPTY goal reminders on startup and stamp ``last_reminded_at``."""
        if self._shutting_down:
            return None
        reminders = get_due_reminders(today=today, mark_reminded=True)
        if not reminders:
            return None
        if self._reminders_dialog is not None:
            self._reminders_dialog.close()
        dialog = GoalRemindersDialog(reminders, today=today, parent=self)
        dialog.manage_goals_requested.connect(self.open_goals_window)
        dialog.snoozed.connect(self._on_goals_changed)
        dialog.finished.connect(lambda _res: setattr(self, "_reminders_dialog", None))
        self._reminders_dialog = dialog
        dialog.show()
        return dialog

    def open_intel_window(self):
        """Open the daily briefing, creating it on first use."""
        from system_sl.frontend.gui.intel_window import DailyIntelWindow

        if self.intel_window is None:
            self.intel_window = DailyIntelWindow(self.intel_service)
            self.intel_window.tasks_requested.connect(self.open_tasks_window)
            self.intel_window.settings_requested.connect(lambda: self.open_settings())
            self.intel_window.enabled_changed.connect(self._sync_intel_enabled_check)
        self.intel_window.show()
        self.intel_window.raise_()
        self.intel_window.activateWindow()

    def _on_intel_briefing_ready(self, briefing):
        if self.intel_window is not None:
            self.intel_window.handle_background_briefing(briefing)

    def _toggle_daily_intel(self, enabled: bool) -> None:
        self.intel_service.set_enabled(enabled)
        if enabled:
            if self.intel_scheduler is not None:
                self.intel_scheduler.check()
            if self.intel_window is not None:
                self.intel_window.reload()
        elif self.intel_window is not None:
            self.intel_window.reload()

    def _sync_intel_enabled_check(self, enabled: bool) -> None:
        check = getattr(self, "intel_enabled_check", None)
        if check is None:
            return
        check.blockSignals(True)
        check.setChecked(bool(enabled))
        check.blockSignals(False)

    def _open_intel_preferences(self) -> None:
        from system_sl.frontend.gui.intel_window import IntelPreferencesDialog

        dialog = IntelPreferencesDialog(self.intel_service, self)
        if dialog.exec():
            self._sync_intel_enabled_check(
                bool(self.intel_service.get_config().get("enabled", False))
            )
            if self.intel_window is not None:
                self.intel_window.reload()

    def _reset_news_preferences(self) -> None:
        answer = QMessageBox.question(
            self,
            "Reset News Preferences",
            "Clear Daily Intel likes, dislikes, saved articles and topic choices?\n"
            "Your Player Profile and quests will not be changed.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.intel_service.reset_preferences()
        if self.intel_window is not None:
            self.intel_window.reload()
        QMessageBox.information(self, "Daily Intel", "News preferences have been reset.")

    def notification_autostart(self):
        self.autostart.toggle()
        message_box = QMessageBox()
        message_box.setWindowTitle("Auto Start")
        if self.check_box.isChecked():
            message_box.setText("Enabled AutoStart")
        else:
            message_box.setText("Disabled AutoStart")
        message_box.exec()

    def _start_notifier(self, notify_now: bool = True):
        """Run the hourly task reminder inside this process."""
        if self.notifier_controller is not None:
            return
        self.notifier_view = SystemNotification()
        self.notifier_controller = BackgroundServiceController(self.notifier_view)
        if notify_now:
            self.notifier_controller.poll_and_render_task()

    def _stop_notifier(self):
        """Stop reminding and tear down the HUD window."""
        if self.notifier_controller is not None:
            self.notifier_controller.stop()
            self.notifier_controller.deleteLater()
            self.notifier_controller = None
        if self.notifier_view is not None:
            self.notifier_view.hide()
            self.notifier_view.deleteLater()
            self.notifier_view = None

    def _toggle_notifications(self, enabled):
        save_notifications_enabled(enabled)
        if enabled:
            # The user just asked for reminders, so confirm immediately
            # instead of leaving them waiting an hour for the first tick.
            self._start_notifier(notify_now=True)
        else:
            self._stop_notifier()

    def sync_google_tasks(self):
        if self._sync_thread is not None:
            # A second click while syncing cancels it, so a sign-in the
            # Player abandoned in the browser doesn't hold the button for the
            # full sign-in timeout.
            self._sync_cancel.set()
            self.google_button.setEnabled(False)
            self._set_sidebar_button_label(self.google_button, "Cancelling...")
            return
        self._set_sidebar_button_label(self.google_button, "Syncing... (cancel)")

        # An unparented, tracked thread: quitting cannot destroy it mid-sync,
        # and cancelling the sign-in lets it end promptly (see _shutdown_for_quit).
        self._sync_cancel = threading.Event()
        self._sync_worker = _GoogleSyncWorker(self._sync_cancel)
        self._sync_thread = new_worker_thread(self._sync_worker)
        self._sync_worker.finished.connect(self._on_google_sync_finished)
        self._sync_worker.failed.connect(self._on_google_sync_failed)
        self._sync_thread.finished.connect(self._cleanup_google_sync)
        self._sync_thread.start()

    def _on_google_sync_finished(self, imported: int, skipped: int):
        if self._sync_cancel.is_set():
            return
        if imported == 0 and skipped == 0:
            text = "No upcoming Google Tasks found."
        else:
            text = f"Imported {imported} task(s) from Google Tasks."
            if skipped:
                text += f"\n{skipped} already in your quest list were skipped."
        QMessageBox.information(self, "Google Sync", text)

    def _on_google_sync_failed(self, error: str):
        if self._sync_cancel.is_set():
            return  # the Player cancelled; nothing to report
        QMessageBox.warning(self, "Google Sync Failed", error)

    def _cleanup_google_sync(self):
        self.google_button.setEnabled(True)
        self._set_sidebar_button_label(self.google_button, "Google")
        # The thread and worker are owned by the worker-thread tracker until
        # they have really finished; dropping them here is enough.
        self._sync_worker = None
        self._sync_thread = None

    def change_notification_sound(self):
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Select Notification Sound",
            str(default_sounds_dir()),
            "Audio Files (*.wav *.mp3)",
        )
        if file_path:
            try:
                set_sound_setting(file_path)
                play_sound(file_path)
                QMessageBox.information(self, "Success", "Notification sound updated!")
            except Exception as e:
                QMessageBox.warning(self, "Error", f"Failed to set sound:\n{str(e)}")

    def install_desktop_shortcut(self):
        """Move the AppImage to ~/Applications and add a menu entry for it."""
        result = install_desktop_entry()
        if result == 0:
            QMessageBox.information(
                self,
                "Success",
                f"THE SYSTEM is installed at:\n{os.environ['APPIMAGE']}\n\n"
                "It now appears in your applications menu.",
            )
        else:
            QMessageBox.warning(self, "Failed", "Could not install the app.\nMake sure you're running from the AppImage.")

    def show_about_dialog(self):
        """Show the About dialog with version information."""
        QMessageBox.about(
            self,
            "About THE SYSTEM",
            f"<b>THE SYSTEM</b><br>"
            f"Version: {__version__}<br>"
            f"<br>"
            f"A Solo Leveling-inspired task management system.<br>"
            f"<br>"
            f"© 2024–2026 sproutcake23<br>"
            f"Licensed under GPL-3.0",
        )

    def _on_theme_combo_changed(self, index: int) -> None:
        if index < 0:
            return
        mode = self.theme_combo.itemData(index)
        if isinstance(mode, str) and mode != self.theme_manager.mode:
            self.theme_manager.set_mode(mode, persist=True)

    def _toggle_auto_update(self):
        enabled = self.auto_update_check.isChecked()
        save_auto_update_preference(enabled)

    def _check_for_updates(self):
        if not load_auto_update_preference():
            return
        self.update_thread = UpdateCheckThread()
        self.update_thread.update_complete.connect(self._on_update_complete)
        self.update_thread.start()

    def _on_update_complete(self, success, message):
        if success:
            QMessageBox.information(self, "Auto Update", message)
        else:
            if "Updated to" not in message:
                QMessageBox.warning(self, "Auto Update", message)


# # ─── ADD THIS RELOADER CLASS AT THE TOP OF YOUR FILE ──────────────────
# class DevelopmentAutoReloader(QObject):
#     """Watches the source file and instantly swaps the process in RAM when you save."""
#     def __init__(self, app_instance: QApplication):
#         super().__init__()
#         self.app = app_instance
#         self.watcher = QFileSystemWatcher()
        
#         # Monitor the absolute path of this main.py file
#         self.script_path = os.path.abspath(sys.argv[0])
#         self.watcher.addPath(self.script_path)
#         self.watcher.fileChanged.connect(self.trigger_hot_reload)
#         print(f"[RELOADER] Monitoring file for live RAM updates: {self.script_path}")

#     @Slot(str)
#     def trigger_hot_reload(self, path: str):
#         print("\n[RELOADER] Change detected! Swapping process in RAM...")
        
#         # Cross-platform check for compiled executable deployment vs source development
#         if getattr(sys, "frozen", False):
#             # Deployed Mode: The executable spawns itself directly
#             subprocess.Popen([sys.executable] + sys.argv[1:])
#         else:
#             # Development Mode: Python spawns the live script file
#             subprocess.Popen([sys.executable, self.script_path] + sys.argv[1:])
        
#         # Kill this old instance out of memory instantly
#         self.app.quit()
#         os._exit(0)

def _finish_check(flag, ok, details):
    """Report a --check-* result and exit with it.

    Windows release builds have no console, so the workflow reads the report
    file named after the flag, and the exit code.
    """
    report = sys.argv[sys.argv.index(flag) + 1:]
    if report:
        with open(report[0], "w", encoding="utf-8") as report_file:
            report_file.write(details + "\n")
    print(details)
    sys.stdout and sys.stdout.flush()
    # Skip Qt teardown: the check is over, and a crash there would hide its result.
    os._exit(0 if ok else 1)


def _run_ocr_check():
    from system_sl.chatbot.documents import check_ocr

    ok, details = check_ocr()
    _finish_check("--check-ocr", ok, details)


def _run_theme_check():
    """Verify the frozen build can run wallust and map its palette to tokens."""
    import tempfile

    from PIL import Image

    from system_sl.utils.theme_gen import DEFAULT_TOKENS
    from system_sl.utils.wallust_theme import find_wallust, generate_wallust_tokens

    problems = []
    binary = find_wallust()
    if not binary:
        problems.append("wallust is not bundled")
    else:
        try:
            with tempfile.TemporaryDirectory() as directory:
                image_path = os.path.join(directory, "check.png")
                image = Image.new("RGB", (48, 48))
                pixels = image.load()
                for y in range(48):
                    for x in range(48):
                        pixels[x, y] = (int(255 * x / 47), int(255 * y / 47), 128)
                image.save(image_path)

                tokens = generate_wallust_tokens(image_path, use_cache=False)
                missing = [key for key in DEFAULT_TOKENS if not tokens.get(key)]
                if missing:
                    problems.append("missing tokens: " + ", ".join(sorted(missing)))
                if tokens == DEFAULT_TOKENS:
                    problems.append("wallust fell back to the built-in palette")
        except Exception as exc:
            problems.append(f"{type(exc).__name__}: {exc}")

    details = "Theme check failed: " + "; ".join(problems) if problems else "Theme check passed"
    if binary:
        details += f" ({binary})"
    _finish_check("--check-theme", not problems, details)


def _run_vector_check():
    """Verify the frozen build can build persona vectors offline.

    This is the embedding-model equivalent of ``--check-ocr``: it proves the
    model and torch made it into the bundle, and that the retired spaCy
    backend did not.
    """
    problems = []
    description = "embedding model"
    try:
        from system_sl.core.vector_converter import (
            SENTENCE_TRANSFORMER_MODEL,
            _setup_instance,
            model_source,
        )

        description = SENTENCE_TRANSFORMER_MODEL
        source = model_source()
        if not Path(source).is_dir():
            # In a release build the model must be bundled. Falling back to the
            # HuggingFace id means the app would need the network on first run.
            problems.append(f"model is not bundled (resolved to {source!r})")
        else:
            model = _setup_instance.get_model()
            vector = model.encode(
                "build the priority engine", normalize_embeddings=True
            )
            if len(vector) != 384:
                problems.append(f"embedding dimension {len(vector)} != 384")
            norm = float((vector ** 2).sum() ** 0.5)
            if abs(norm - 1.0) > 1e-3:
                problems.append(f"embedding is not normalized (norm={norm:.4f})")

        try:
            import spacy  # noqa: F401
        except ImportError:
            pass
        else:
            problems.append("spaCy is still bundled")
    except Exception as exc:
        problems.append(f"{type(exc).__name__}: {exc}")
        cause = exc.__cause__
        while cause is not None:
            problems.append(f"caused by {type(cause).__name__}: {cause}")
            cause = cause.__cause__

    details = (
        "Vector check failed: " + "; ".join(problems)
        if problems
        else f"Vector check passed ({description})"
    )
    _finish_check("--check-vector", not problems, details)


def _run_gui_check():
    """Exercise what trimming the bundle could break, and exit with the result."""
    from googleapiclient.discovery_cache import get_static_doc
    from PySide6.QtCore import QElapsedTimer, QUrl
    from PySide6.QtMultimedia import QMediaPlayer
    from system_sl.utils.audio_manager import list_available_sounds

    problems = []
    try:
        app = QApplication(sys.argv)
        initialize_icons()
        get_theme_manager(app).start()
        window = MainWindow()
        window.show()
        window.open_tasks_window()
        window.tasks_window.close()
        app.processEvents()
        if get_icon("tasks").pixmap(16, 16).isNull():
            problems.append("icons do not render")

        sounds = list_available_sounds()
        if not sounds:
            problems.append("no bundled sounds")
        else:
            # Longer than check_audio_duration() waits: a cold start is slow.
            player = QMediaPlayer()
            player.setSource(QUrl.fromLocalFile(sounds[0]))
            waited = QElapsedTimer()
            waited.start()
            finished = (QMediaPlayer.MediaStatus.LoadedMedia, QMediaPlayer.MediaStatus.InvalidMedia)
            while player.mediaStatus() not in finished and waited.elapsed() < 20000:
                app.processEvents()
            if player.mediaStatus() != QMediaPlayer.MediaStatus.LoadedMedia:
                problems.append(
                    f"could not load {os.path.basename(sounds[0])}: "
                    f"{player.mediaStatus().name} {player.errorString()!r}"
                )

        if not get_static_doc("tasks", "v1"):
            problems.append("the Google Tasks API description is missing")
    except Exception as e:
        problems.append(f"{type(e).__name__}: {e}")

    details = "GUI check failed: " + "; ".join(problems) if problems else "GUI check passed"
    _finish_check("--check-gui", not problems, details)


def main():
    from system_sl.utils.logging_setup import configure_logging

    configure_logging()
    from system_sl.utils.audio_manager import initialize_audio

    initialize_audio()
    if "--check-ocr" in sys.argv:
        _run_ocr_check()
    if "--check-gui" in sys.argv:
        _run_gui_check()
    if "--check-theme" in sys.argv:
        _run_theme_check()
    if "--check-vector" in sys.argv:
        _run_vector_check()

    # The background notifier. The frozen binary and the console script reach
    # this through entry.py, which dispatches before importing the GUI stack.
    # A direct "python main.py --bg" lands here instead, so it is handled
    # before the QApplication is created: notifier.main() makes its own, and
    # a second one aborts with "Please destroy the QApplication singleton".
    if "--bg" in sys.argv:
        from system_sl.frontend.gui.notifier import main as notifier_main
        return notifier_main()

    # Handle --install-desktop flag before Qt initialization
    if "--install-desktop" in sys.argv:
        return install_desktop_entry()

    # Swap in a staged AppImage replacement before anything else touches disk.
    apply_pending_update()

    app = QApplication(sys.argv)

    # Initialize icon system (loads FontAwesome fonts)
    initialize_icons()

    # Apply the saved theme (and icon colours) before any window is created.
    get_theme_manager(app).start()
    app.setQuitOnLastWindowClosed(False)
    initialize_application_autostart()

    # reload = DevelopmentAutoReloader(app)

    # Do not copy the API key into os.environ. create_llm() is handed the key
    # explicitly, and exporting it here froze the key loaded at startup: a key
    # entered later in the settings dialog was ignored for the rest of the
    # process and then written back over the stored one.
    #
    # The LLM is deliberately not configured here. Task management, ranking and
    # notifications all work without a provider, so a first-run player is never
    # blocked by a missing API key. The chat panel prompts for one the first
    # time a message is sent.

    splash = _make_splash()
    if splash is not None:
        splash.show()
        app.processEvents()

    try:
        main_window = MainWindow()
        main_window.show()
        if splash is not None:
            splash.finish(main_window)
        # Load the embedding model off the GUI thread; the sidebar shows the
        # status. Done here rather than in MainWindow.__init__ so tests that
        # construct the window never load the model or touch the network.
        main_window.start_model_warmup()
        main_window._check_for_updates()

    except Exception:
        if splash is not None:
            splash.close()
        import traceback
        traceback.print_exc()
        sys.exit(1)

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
