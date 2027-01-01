import logging
import json
import os
import sys
import threading
from pathlib import Path
from urllib.parse import urlparse


from system_sl.frontend.gui.desktop_entry import install_desktop_entry
from PySide6.QtCore import QEvent, QSize, QTimer, QSettings, Qt, QObject, Signal
from PySide6.QtGui import QAction, QColor, QFont, QIcon, QKeySequence, QPainter, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QMainWindow,
    QWidget,
    QSplitter,
    QFrame,
    QPushButton,
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QVBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QInputDialog,
    QLayout,
    QSizePolicy,
    QSlider,
    QSystemTrayIcon,
    QMenu,
)
from system_sl.utils.notification_settings import (
    load_notification_interval_minutes,
    load_notifications_enabled,
)
from system_sl.frontend.gui.background_tasks_widget import BackgroundTasksWidget
from system_sl.frontend.gui.data_issue_reporter import DataIssueMonitor
from system_sl.frontend.gui.settings_window import SettingsPane
from system_sl.frontend.gui.toast import (
    get_corner_overlay,
    show_center_toast,
    show_progress_toast,
    show_toast,
)
from system_sl.frontend.gui.tab_workspace import (
    ACTIVITY,
    AGENT,
    GOALS,
    INTEL,
    SETTINGS,
    TASKS,
    TabWorkspace,
)
from system_sl.frontend.gui.motion import animate_width
from system_sl.frontend.gui.theme import THEME_MODE_LABELS, THEME_MODES
from system_sl.frontend.gui.theme_manager import get_theme_manager
from system_sl.frontend.gui.transparency import (
    DEFAULT_TRANSPARENCY,
    MAX_TRANSPARENCY,
    MIN_TRANSPARENCY,
    TRANSPARENCY_STEP,
    WINDOW_TRANSPARENCY_KEY,
    apply_window_transparency,
    clamp_transparency,
    load_transparency,
    transparency_tooltip,
)
from system_sl.frontend.gui.icons import get_icon, initialize_icons
from system_sl import __version__
from system_sl.utils import (
    CrossPlatformAutostart,
    SystemNotification,
    get_tasks_file_path,
    secure_storage,
)
from system_sl.services import BackgroundServiceController, DailyIntelScheduler
from system_sl.services.background_tasks import get_background_task_manager
from system_sl.services.aw_daemon import (
    configured_break_minutes,
    enable_activitywatch,
    set_break_minutes,
)
from system_sl.services.aw_env import support_status as aw_support_status
from system_sl.services import aw_binaries
from system_sl.services.aw_installer import install_aw
from system_sl.services.aw_provider import (
    DEFAULT_EXTERNAL_URL,
    MODE_EXTERNAL,
    MODE_MANAGED,
    MODE_OFF,
    detect_aw,
    get_provider,
    mark_install_prompt_dismissed,
    probe_server,
    set_aw_mode,
    should_offer_install,
)
from system_sl.utils.autostart_migration import initialize_application_autostart
from system_sl.utils.worker_threads import (
    new_worker_thread,
    run_in_background,
    shutdown_workers,
)
from system_sl.utils.i18n import tr
from system_sl.utils.paths import get_asset_path
from system_sl.utils.tab_session import RESTORE_TABS_DEFAULT, RESTORE_TABS_KEY
from system_sl.utils.auto_updater import (
    UpdateCheckThread,
    UpdateDownloadThread,
    apply_pending_update,
    get_current_version,
    load_auto_update_preference,
    save_auto_update_preference,
)

logger = logging.getLogger(__name__)


class _AWInstallWorker(QObject):
    """Downloads and installs the managed ActivityWatch components off the GUI thread."""

    progress = Signal(int, int)
    finished = Signal(object)
    failed = Signal(str)

    def run(self) -> None:
        def _progress(done: int, total: int | None) -> None:
            self.progress.emit(done, total or 0)

        try:
            result = install_aw(progress_cb=_progress)
        except Exception as exc:
            self.failed.emit(f"{type(exc).__name__}: {exc}")
            return
        self.finished.emit(result)


class _SearxngInspectWorker(QObject):
    """Probe a SearXNG URL and Docker availability off the GUI thread."""

    finished = Signal(object)

    def __init__(self, url: str):
        super().__init__()
        self.url = url

    def run(self) -> None:
        from system_sl.services import searxng

        try:
            status = searxng.setup_status(self.url)
        except Exception as exc:
            logger.debug("could not inspect SearXNG", exc_info=True)
            status = searxng.SetupStatus(
                url=self.url, state="invalid", detail=f"{type(exc).__name__}: {exc}"
            )
        self.finished.emit(status)


class _SearxngActionWorker(QObject):
    """Install or start the managed SearXNG stack off the GUI thread."""

    progress = Signal(str)
    finished = Signal(str)
    failed = Signal(str)

    def __init__(self, action: str):
        super().__init__()
        self.action = action
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def run(self) -> None:
        from system_sl.services import searxng

        try:
            if self.action == "install":
                url = searxng.install_searxng(
                    progress_cb=self.progress.emit,
                    cancel_event=self._cancel_event,
                )
            else:
                url = searxng.start_managed(
                    progress_cb=self.progress.emit,
                    cancel_event=self._cancel_event,
                )
        except Exception as exc:
            self.failed.emit(str(exc) or f"{type(exc).__name__}: {exc}")
            return
        self.finished.emit(url)


class _SearxngHealWorker(QObject):
    """Best-effort background start of the managed stack at launch."""

    finished = Signal(bool)

    def __init__(self, url: str):
        super().__init__()
        self.url = url

    def run(self) -> None:
        from system_sl.services import searxng

        try:
            ok = searxng.auto_heal(self.url)
        except Exception:
            logger.debug("SearXNG auto-heal failed", exc_info=True)
            ok = False
        self.finished.emit(ok)


class _ModelWarmupWorker(QObject):
    """Loads the embedder off the GUI thread, reporting download progress."""

    progress = Signal(int, int)
    failed = Signal(str)

    def run(self) -> None:
        def _progress(done: int, total: int | None) -> None:
            self.progress.emit(done, total or 0)

        try:
            from system_sl.core.vector_converter import get_shared_model

            get_shared_model(progress_cb=_progress)
        except Exception as exc:
            self.failed.emit(f"{type(exc).__name__}: {exc}")
            return


class _GoogleSyncWorker(QObject):
    """Runs the Google Tasks sync off the UI thread, since sign-in can wait on the browser."""

    finished = Signal(int, int)
    failed = Signal(str)

    def __init__(self, cancel_event: threading.Event):
        super().__init__()
        self.cancel_event = cancel_event

    def run(self):
        from system_sl.core import GoogleSyncEngine, TasksProvider
        from system_sl.utils.google_api import GoogleSyncCancelled, GoogleSyncError

        try:
            engine = GoogleSyncEngine(cancel_event=self.cancel_event)
            imported, skipped = engine.execute_sync(TasksProvider(engine.client))
            self.finished.emit(imported, skipped)
        except GoogleSyncCancelled:
            return
        except GoogleSyncError as e:
            self.failed.emit(str(e))
        except Exception as e:
            self.failed.emit(f"{type(e).__name__}: {e}")


class _ActivitySupportWorker(QObject):
    """Probe the ActivityWatch environment off the GUI thread.

    ``support_status()`` scans every same-uid process for its environment and
    the provider ``status()`` adds a liveness check; together they cost a few
    hundred milliseconds. That is fine behind a background thread but not on
    the path that builds the main window.
    """

    finished = Signal(object, object)  # (support, status)

    def run(self):
        support = None
        status = None
        try:
            support = aw_support_status()
            if support is not None and support.supported:
                status = get_provider().status()
        except Exception:
            logger.debug("could not probe ActivityWatch support", exc_info=True)
        self.finished.emit(support, status)


SIDEBAR_BUTTON_SIZE = 36
# Horizontal inset of the rail's contents when collapsed. The rail card has a
# 14px radius and a 1px border, so the buttons need ~6px of horizontal and
# ~12px of vertical clearance for their own 8px-radius corners never to clip
# against the rail's rounded corners (including the first/last buttons).
SIDEBAR_RAIL_RIGHT_MARGIN = 6
SIDEBAR_VERTICAL_MARGIN = 12
SIDEBAR_SPACING = 10
SETTINGS_SECTION_GAP = 12
UNCONSTRAINED_WIDTH = 16777215  # QWIDGETSIZE_MAX
RAIL_COLLAPSED_WIDTH = 52
RAIL_EXPANDED_WIDTH = 196
PANEL_RADIUS = 14
# Hysteresis bands for the responsive shell: collapse below the first value,
# restore only once the window is widened past the second, so dragging near a
# breakpoint cannot make the sidebar/dock flicker.
DOCK_COLLAPSE_WIDTH = 960
DOCK_RESTORE_WIDTH = 1000
SIDEBAR_COLLAPSE_WIDTH = 840
SIDEBAR_RESTORE_WIDTH = 880


def _clean_aw_url(raw: str) -> str | None:
    """Normalize an external ActivityWatch URL, or None when it is unusable."""
    url = " ".join(str(raw or "").split()).rstrip("/")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return url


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
        icon_path = get_asset_path("system-sl.png")
        if icon_path.is_file():
            self.setWindowIcon(QIcon(str(icon_path)))

        self.settings = QSettings("system-sl", "AppConfig")
        self.theme_manager = get_theme_manager()
        self.theme_manager.start()
        self._theme_status_text = self.theme_manager.status_message

        self.autostart = CrossPlatformAutostart()
        self.notifier_view = None
        self.notifier_controller = None
        self.intel_scheduler = None
        self.knowledge_scheduler = None
        self._intel_service = None
        self._reminders_dialog = None
        self.update_thread = None
        self._update_check_thread = None
        self._update_download_thread = None
        self._update_progress_card = None
        self._sync_thread = None
        self._sync_worker = None
        self._sync_cancel = threading.Event()
        self._aw_install_thread = None
        self._aw_install_worker = None
        self._searxng_status_worker = None
        self._searxng_select_worker = None
        self._searxng_action_thread = None
        self._searxng_action_worker = None
        self._searxng_heal_worker = None
        self._searxng_combo_guard = False
        self._model_warmup_thread = None
        self._model_warmup_worker = None
        self._allow_exit = False
        self._shutting_down = False
        self.close_to_tray_enabled = self.settings.value(
            "close_to_tray", False, type=bool
        )
        self.sidebar_collapsed = self.settings.value(
            "sidebar_collapsed", False, type=bool
        )
        self._sidebar_auto_collapsed = False
        self._sidebar_narrow_override = False
        self._narrow_sidebar = False
        self.tray_icon = None
        self._setup_tray_icon()
        secure_storage.register_fallback_warning_callback(self._show_fallback_warning)
        self.theme_manager.themeChanged.connect(self._on_theme_changed)
        self.theme_manager.statusChanged.connect(self._on_theme_status)
        self.theme_manager.modeChanged.connect(self._sync_theme_mode_controls)

        from system_sl.frontend.gui.backdrop import AmbientBackdrop

        main_container = AmbientBackdrop()
        self.setCentralWidget(main_container)
        apply_window_transparency(self, load_transparency(self.settings))
        layout = QHBoxLayout(main_container)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)

        # left box (collapsible sidebar)
        self._sidebar = QWidget()
        self._sidebar.setObjectName("sidebarRail")
        self._sidebar_layout = QVBoxLayout(self._sidebar)
        left_layout = self._sidebar_layout
        left_layout.setSpacing(SIDEBAR_SPACING)

        self.sidebar_toggle = QPushButton()
        self.sidebar_toggle.setObjectName("sidebarToggle")
        self.sidebar_toggle.setFixedSize(SIDEBAR_BUTTON_SIZE, SIDEBAR_BUTTON_SIZE)
        self.sidebar_toggle.setToolTip("Collapse or expand the sidebar (Ctrl+Shift+S)")
        self.sidebar_toggle.setAccessibleName("Toggle sidebar")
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

        self.activity_button = QPushButton("Activity")
        self.activity_button.setIcon(get_icon("activity"))
        self.activity_button.setToolTip("Local window usage by day")
        self.activity_button.clicked.connect(self.open_activity_window)

        self.goals_button = QPushButton("Goals")
        self.goals_button.setIcon(get_icon("goals"))
        self.goals_button.clicked.connect(self.open_goals_window)

        self.google_button = QPushButton("Google")
        self.google_button.setIcon(get_icon("google"))
        self.google_button.clicked.connect(self.sync_google_tasks)

        self.settings_button = QPushButton("Settings")
        self.settings_button.setIcon(get_icon("settings"))
        self.settings_button.clicked.connect(lambda: self.open_settings())

        self._sidebar_labels = {}
        for btn in (
            self.task_button,
            self.intel_button,
            self.activity_button,
            self.goals_button,
            self.google_button,
            self.settings_button,
        ):
            btn.setObjectName("sidebarNav")
            btn.setCheckable(True)
            btn.setFixedHeight(SIDEBAR_BUTTON_SIZE)
            btn.setCursor(Qt.PointingHandCursor)
            self._sidebar_labels[btn] = btn.text()
            btn.setAccessibleName(btn.text())

        left_layout.addWidget(self.task_button)
        left_layout.addWidget(self.intel_button)
        left_layout.addWidget(self.activity_button)
        left_layout.addWidget(self.goals_button)
        left_layout.addWidget(self.google_button)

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
        self.profile_hint.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum
        )
        self.profile_hint.setAlignment(
            Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft
        )
        self.profile_hint.clicked.connect(self.open_goals_window)
        left_layout.addWidget(self.profile_hint)
        self._goals_missing = False
        self._goals_checked = False

        self.theme_quick_btn = QPushButton("Theme")
        self.theme_quick_btn.setObjectName("themeQuick")
        self.theme_quick_btn.setIcon(get_icon("theme"))
        self.theme_quick_btn.setFixedHeight(SIDEBAR_BUTTON_SIZE)
        self.theme_quick_btn.setCursor(Qt.PointingHandCursor)
        self.theme_quick_btn.setToolTip("Cycle theme: Default / Light / Dark / Dynamic")
        self.theme_quick_btn.setAccessibleName("Cycle theme mode")
        self.theme_quick_btn.clicked.connect(self._cycle_theme_mode)
        self._sidebar_labels[self.theme_quick_btn] = "Theme"
        self._set_sidebar_button_label(self.theme_quick_btn, "Theme")
        self._sync_theme_mode_controls(self.theme_manager.mode)

        left_layout.addStretch(1)
        left_layout.addWidget(self.theme_quick_btn)
        left_layout.addWidget(self.settings_button)

        # right box — split pane: primary feature tabs (~70%) + Agent dock (~30%)
        self._general_settings_page = self._build_general_settings_page()
        self.tab_workspace = TabWorkspace(self._create_tab_page, self)
        self.tab_workspace.tabs.currentChanged.connect(self._sync_sidebar_active)
        self._sync_sidebar_active()
        # Single persistent Hide/Show Agent toggle: a square icon-only corner
        # widget styled like the left sidebar toggle, pinned to the true
        # top-right of the tab bar even when the dock itself is hidden.
        self.dock_corner_toggle = QPushButton()
        self.dock_corner_toggle.setObjectName("sidebarToggle")
        self.dock_corner_toggle.setFixedSize(SIDEBAR_BUTTON_SIZE, SIDEBAR_BUTTON_SIZE)
        self.dock_corner_toggle.setCursor(Qt.PointingHandCursor)
        self.dock_corner_toggle.clicked.connect(self._on_dock_toggle_clicked)
        # The Tasks page's Low-Energy toggle lives in the same corner row as
        # the Agent toggle so the two controls share one vertical center.
        self.low_energy_corner_button = QPushButton()
        self.low_energy_corner_button.setIcon(get_icon("energy"))
        self.low_energy_corner_button.setCheckable(True)
        self.low_energy_corner_button.setCursor(Qt.PointingHandCursor)
        self.low_energy_corner_button.setStyleSheet(
            "QPushButton { background: transparent; border: 1px solid #333333; "
            "color: #aaaaaa; padding: 2px 8px; font-size: 11px; }"
            "QPushButton:checked { border-color: #ffd700; color: #ffd700; }"
        )
        self.low_energy_corner_button.setVisible(False)
        self.dock_corner_container = QWidget()
        self.dock_corner_container.setMinimumHeight(SIDEBAR_BUTTON_SIZE)
        self.dock_corner_layout = QHBoxLayout(self.dock_corner_container)
        self.dock_corner_layout.setContentsMargins(0, 0, 12, 0)
        self.dock_corner_layout.setSpacing(8)
        self.dock_corner_layout.addWidget(
            self.low_energy_corner_button, 0, Qt.AlignmentFlag.AlignVCenter
        )
        self.dock_corner_layout.addWidget(
            self.dock_corner_toggle, 0, Qt.AlignmentFlag.AlignVCenter
        )
        self.tab_workspace.tabs.tabBar().setMinimumHeight(SIDEBAR_BUTTON_SIZE)
        self.tab_workspace.tabs.setCornerWidget(
            self.dock_corner_container, Qt.Corner.TopRightCorner
        )
        # setCornerWidget reparents into the tab widget's layout, which hides
        # the container — show it again right after mounting so it is always
        # visible, dock collapsed or not.
        self.dock_corner_container.show()
        self.dock_corner_toggle.show()
        self.tab_workspace.tabs.currentChanged.connect(self._sync_corner_controls)
        self.tab_workspace.tab_created.connect(self._sync_corner_controls)
        self.tab_workspace.tab_closed.connect(self._sync_corner_controls)
        self._sync_corner_controls()
        self.agent_dock_panel = self._create_tab_page(AGENT)
        self.agent_dock_panel.setObjectName("agentDockPanel")
        self.agent_dock_panel.set_docked(True)
        self.agent_dock_panel.settings_requested.connect(
            lambda: self.open_settings(SettingsPane.LLM_TAB)
        )
        self.agent_dock_panel.goals_changed.connect(self._on_goals_changed)
        self.agent_dock_panel.tasks_changed.connect(
            lambda: self.tab_workspace.open_or_focus(TASKS)
        )
        self.agent_dock_panel.busy_changed.connect(self._on_chat_busy_changed)

        self.agent_dock = QFrame()
        self.agent_dock.setObjectName("agentDock")
        self.agent_dock.setMinimumWidth(240)
        dock_layout = QVBoxLayout(self.agent_dock)
        dock_layout.setContentsMargins(0, 0, 0, 0)
        dock_layout.setSpacing(0)
        dock_layout.addWidget(self.agent_dock_panel, stretch=1)

        self.splitter = QSplitter(Qt.Orientation.Horizontal, main_container)
        self.splitter.setObjectName("mainSplitter")
        self.splitter.setHandleWidth(8)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.addWidget(self.tab_workspace)
        self.splitter.addWidget(self.agent_dock)
        self.splitter.setStretchFactor(0, 7)
        self.splitter.setStretchFactor(1, 3)
        self.splitter.splitterMoved.connect(self._save_splitter_sizes)
        self._agent_dock_user_collapsed = self.settings.value(
            "agent_dock_collapsed", False, type=bool
        )
        self._splitter_ratio = self._load_splitter_ratio()
        self._applying_splitter_sizes = False
        self._dock_auto_collapsed = False
        self._narrow_dock = False
        self._in_responsive_layout = False
        # Restore the saved dock state through the single visibility helper so
        # the dock, both toggle buttons and the splitter all agree. This must
        # run after the dock panel was added to the dock layout (addWidget
        # hides a widget) — visibility is applied last, here. user_action=True
        # re-persists the restored preference through the helper itself so the
        # settings write lives in exactly one place.
        self._set_dock_visible(
            not self._agent_dock_user_collapsed, user_action=True
        )

        layout.addWidget(self._sidebar)
        layout.addWidget(self.splitter, stretch=1)
        self._main_layout = layout
        QTimer.singleShot(0, self._apply_splitter_sizes)

        # Browser-like tab shortcuts. Ctrl+T toggles the docked Agent, and
        # Ctrl+Shift+T restores the browser's reopen-closed-tab behaviour.
        # Ctrl+Shift+S (sidebar) is unaffected.
        QShortcut(QKeySequence("Ctrl+T"), self, activated=self._toggle_agent_dock)
        QShortcut(
            QKeySequence("Ctrl+Shift+T"), self, activated=self._reopen_closed_tab
        )
        QShortcut(QKeySequence("Ctrl+W"), self, activated=self._close_current_tab)
        QShortcut(
            QKeySequence("Ctrl+Tab"),
            self,
            activated=lambda: self.tab_workspace.next_tab(1),
        )
        QShortcut(
            QKeySequence("Ctrl+Shift+Tab"),
            self,
            activated=lambda: self.tab_workspace.next_tab(-1),
        )

        self.tab_workspace.restore_session(
            restore=self.settings.value(
                RESTORE_TABS_KEY, RESTORE_TABS_DEFAULT, type=bool
            ),
            default_kind=ACTIVITY,
        )

        self._apply_sidebar_state()

        # Daily Intel prepares at most one briefing per local day. The timer
        # lives in the GUI process, so a long-running session rolls over to a
        # new day without needing a restart. The service (and its feed/summary
        # imports) is created on the first tick, not while the window builds.
        QTimer.singleShot(10000, self._check_intel_briefing)
        QTimer.singleShot(15000, self._check_knowledge_links)

        # The reminder used to start unconditionally, so merely opening the
        # app produced a popup even with autostart off. Start it only when the
        # user asked for reminders, and never fire at launch: the hourly timer
        # owns the schedule. (--bg still notifies immediately; that run exists
        # to deliver the login reminder.)
        if load_notifications_enabled():
            self._start_notifier(notify_now=False)

        self._data_issue_monitor = DataIssueMonitor(self)

        self._corner_overlay = get_corner_overlay(self)
        self._bg_tasks_widget = BackgroundTasksWidget(
            self,
            on_layout_changed=self._corner_overlay.reposition,
        )
        self._corner_overlay.set_aux_widget(self._bg_tasks_widget)

        QApplication.instance().aboutToQuit.connect(self._shutdown_for_quit)
        QTimer.singleShot(0, self.check_startup_reminders)

        self._tour = None
        self._tour_checked = False

    def showEvent(self, event):  # noqa: N802 - Qt override
        super().showEvent(event)
        self._apply_responsive_layout()
        if not self._tour_checked:
            self._tour_checked = True
            QTimer.singleShot(900, self._maybe_start_tour)

    def changeEvent(self, event):  # noqa: N802 - Qt override
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange and not self.isMinimized():
            # Restoring from minimise can keep the same size, so resizeEvent
            # alone would never run the responsive pass again.
            QTimer.singleShot(0, self._apply_responsive_layout)

    def _maybe_start_tour(self) -> None:
        """Start the first-run guided tour once, unless disabled/done."""
        if os.environ.get("SYSTEM_SL_NO_TOUR"):
            return
        if getattr(self, "_shutting_down", False):
            return
        try:
            from system_sl.frontend.gui.tour import tour_completed

            if tour_completed():
                return
        except Exception:
            logger.debug("could not read tour state", exc_info=True)
            return
        self.start_guided_tour()

    def start_guided_tour(self) -> None:
        """(Re)run the spotlight tour over the main features."""
        from system_sl.frontend.gui.tour import GuidedTour

        if self._tour is not None:
            self._tour.finish()
            self._tour.deleteLater()
        self._tour = GuidedTour(self, self._build_tour_steps())
        self._tour.start()

    def _build_tour_steps(self):
        from system_sl.frontend.gui.tour import TourStep

        ws = self.tab_workspace

        def _corner_toggle():
            return getattr(self, "dock_corner_toggle", None) or ws

        def _dock_input():
            panel = getattr(self, "agent_dock_panel", None)
            if panel is None:
                return ws
            return getattr(panel, "input_box", None) or panel

        def _show_dock():
            self._focus_agent_dock()

        def _page(kind):
            try:
                return ws.get_page(kind) or ws
            except Exception:
                return ws

        def _notification_page():
            pane = _page(SETTINGS)
            page = getattr(pane, "notification_page", None)
            return page or pane

        return [
            TourStep(
                "Welcome to THE SYSTEM",
                "This is your quest log: tasks ranked by goal impact and "
                "urgency, atomic goals, and an AI mentor in chat. This tour "
                "walks you through every button in about a minute — Skip "
                "any time, and replay it from Settings later.",
                lambda: None,
            ),
            TourStep(
                "Agent dock",
                "The mentor lives in the dock on the right. The Hide Agent "
                "toggle at the top-right corner shows or hides it (Ctrl+T "
                "also toggles it), and the other tabs can be dragged out "
                "of the bar to work in a separate window.",
                _corner_toggle,
            ),
            TourStep(
                "Chat with the SYSTEM",
                "Type here and press Enter. The model dropdown switches "
                "providers/models for this conversation; the paperclip "
                "attaches a document (PDF, text…) the SYSTEM can pull "
                "tasks from. It can also add tasks/goals for you — anything "
                "it proposes waits for your Yes first.",
                _dock_input,
                navigate=_show_dock,
            ),
            TourStep(
                "Tasks & the Eisenhower matrix",
                "Your quests are ranked into DO NOW / PLAN AHEAD / "
                "URGENT · LOW IMPACT / BACKLOG; empty quadrants hide "
                "themselves. Add a task below with a title, optional "
                "description, weight, goal and deadline. Select a task and "
                "press C to complete, R to remove, or E (or double-click) "
                "to edit it; right-click converts it into a goal, and "
                "Suggested shows matches waiting for review.",
                lambda: getattr(_page(TASKS), "matrix", None) or _page(TASKS),
                navigate=lambda: ws.open_or_focus(TASKS),
            ),
            TourStep(
                "Goals",
                "Atomic goals with impact 1–5. Tasks auto-link to goals by "
                "meaning, and suggested matches wait for your review. Add "
                "a goal here; stalled or neglected goals remind you at "
                "startup. Snooze / Unsnooze silences a goal's reminders "
                "for 3, 7 or 14 days (or clears the snooze), and Linked "
                "Tasks shows its tasks.",
                lambda: getattr(_page(GOALS), "goals_table", None) or _page(GOALS),
                navigate=lambda: ws.open_or_focus(GOALS),
            ),
            TourStep(
                "Daily Intel",
                "A personalized daily briefing from trusted feeds, ranked "
                "by your goals and topics. Toggle the Your topics pills or "
                "open Sources & Topics; each story explains what happened, "
                "why it matters, what to learn and a possible action, "
                "cached for offline reading.",
                lambda: _page(INTEL),
                navigate=lambda: ws.open_or_focus(INTEL),
            ),
            TourStep(
                "Activity",
                "Where your time actually went: local ActivityWatch "
                "tracking summarized by day with apps, focus time and "
                "window titles. Nothing here ever leaves this machine.",
                lambda: _page(ACTIVITY),
                navigate=lambda: ws.open_or_focus(ACTIVITY),
            ),
            TourStep(
                "Settings",
                "Everything configurable lives here in tabs: General "
                "(ActivityWatch, web search, knowledge folder, themes), "
                "LLM provider and keys, Goals scoring, Knowledge, Local "
                "Model, Notifications, and News preferences.",
                lambda: _page(SETTINGS),
                navigate=lambda: self.open_settings(),
            ),
            TourStep(
                "Task reminders & sounds",
                "The Notifications tab controls reminders: turn popups on "
                "or off, set the interval (default 1 hour), choose or add "
                "a custom sound, and preview them with Test Sound / Test "
                "Notification. At login the popup appears silently; later "
                "reminders play your sound. In a popup, select a task and "
                "press C to complete it, or Snooze 1h / Snooze Tomorrow / "
                "Mute Task. Login autostart is separate from reminders.",
                _notification_page,
                navigate=lambda: self.open_settings(SettingsPane.NOTIFICATION_TAB),
            ),
        ]

    # ----- tab pages -----

    @property
    def intel_service(self):
        """The Daily Intel service, imported when something first needs it.

        Importing ``system_sl.intel`` pulls the feed, scoring and storage
        stack; none of it is needed to draw the chat window.
        """
        if self._intel_service is None:
            from system_sl.intel import get_intel_service

            self._intel_service = get_intel_service()
        return self._intel_service

    def _check_intel_briefing(self) -> None:
        """Start the daily briefing scheduler on its first tick."""
        if self._shutting_down:
            return
        if self.intel_scheduler is None:
            self.intel_scheduler = DailyIntelScheduler(self.intel_service, self)
            self.intel_scheduler.briefingReady.connect(self._on_intel_briefing_ready)
        self.intel_scheduler.check()

    def _check_knowledge_links(self) -> None:
        """Start the visited-link scheduler on its first tick (if enabled)."""
        if getattr(self, "_shutting_down", False):
            return
        try:
            from system_sl.knowledge.config import load_knowledge_config

            if not load_knowledge_config().enabled:
                return
        except Exception:
            return
        if self.knowledge_scheduler is None:
            from system_sl.services.knowledge_scheduler import KnowledgeScheduler

            self.knowledge_scheduler = KnowledgeScheduler(self)
            self.knowledge_scheduler.started.connect(self._on_knowledge_started)
            self.knowledge_scheduler.finished.connect(self._on_knowledge_finished)
            self.knowledge_scheduler.failed.connect(self._on_knowledge_failed)
        self.knowledge_scheduler.check()

    def _ensure_knowledge_scheduler(self):
        if self.knowledge_scheduler is None:
            from system_sl.services.knowledge_scheduler import KnowledgeScheduler

            self.knowledge_scheduler = KnowledgeScheduler(self)
            self.knowledge_scheduler.started.connect(self._on_knowledge_started)
            self.knowledge_scheduler.finished.connect(self._on_knowledge_finished)
            self.knowledge_scheduler.failed.connect(self._on_knowledge_failed)
        return self.knowledge_scheduler

    def _settings_pane(self):
        pane = self.tab_workspace.get_page(SETTINGS) if hasattr(self, "tab_workspace") else None
        return pane

    def _on_knowledge_started(self) -> None:
        pane = self._settings_pane()
        page = getattr(pane, "knowledge_page", None) if pane is not None else None
        if page is not None:
            page.set_running(True)

    def _on_knowledge_finished(self, status) -> None:
        pane = self._settings_pane()
        page = getattr(pane, "knowledge_page", None) if pane is not None else None
        if page is not None:
            page.set_running(False)
            page.reload()

    def _on_knowledge_failed(self, message: str) -> None:
        pane = self._settings_pane()
        page = getattr(pane, "knowledge_page", None) if pane is not None else None
        if page is not None:
            page.set_running(False)
            page.set_run_status({"error": message})

    def _on_knowledge_saved(self) -> None:
        scheduler = self._ensure_knowledge_scheduler()
        scheduler.reload()

    def _on_knowledge_run_requested(self) -> None:
        scheduler = self._ensure_knowledge_scheduler()
        scheduler.start_run(manual=True)

    def _general_settings(self) -> QWidget:
        """Build the General settings page on first use."""
        if self._general_settings_page is None:
            self._general_settings_page = self._build_general_settings_page()
        return self._general_settings_page

    def prewarm_chat_agent(self) -> None:
        """Build the active conversation's agent while the window is idle.

        The first turn would otherwise pay the provider-SDK import and client
        construction on the send path. This runs once, shortly after the first
        paint, on a worker thread (see ``ChatPanel.prewarm_agent``).
        """
        if getattr(self, "_shutting_down", False):
            return
        workspace = getattr(self, "tab_workspace", None)
        if workspace is None:
            return
        panel = workspace.active_chat_panel()
        if panel is not None and hasattr(panel, "prewarm_agent"):
            panel.prewarm_agent()

    def _all_chat_panels(self):
        """Every Agent panel: workspace tabs plus the persistent right dock."""
        panels = list(self.tab_workspace.chat_panels())
        dock_panel = getattr(self, "agent_dock_panel", None)
        if dock_panel is not None:
            panels.append(dock_panel)
        return panels

    @property
    def chat_panel(self):
        """The Agent page currently on screen in the tab workspace."""
        return self.tab_workspace.active_chat_panel()

    @property
    def tasks_window(self):
        return self.tab_workspace.get_page(TASKS)

    @property
    def goals_window(self):
        return self.tab_workspace.get_page(GOALS)

    @property
    def intel_window(self):
        page = self.tab_workspace.get_page(INTEL)
        # A restored-but-unopened Intel tab is a placeholder; there is nothing
        # to reload yet, and it reads fresh state when it is built.
        return None if getattr(page, "is_placeholder", False) else page

    @property
    def activity_window(self):
        page = self.tab_workspace.get_page(ACTIVITY)
        # A restored-but-unopened Activity tab is a placeholder; nothing to
        # refresh yet, and it reads fresh state when it is built.
        return None if getattr(page, "is_placeholder", False) else page

    def _create_tab_page(self, kind: str, thread_id: str = ""):
        """Build a page for the workspace and wire its app-level signals."""
        if kind == AGENT:
            from system_sl.frontend.gui.chat_panel import ChatPanel
            from system_sl.chatbot.memory import new_thread_id

            # A new Agent tab starts a genuinely fresh conversation; saved
            # tabs pass their thread id so they reopen their own history.
            panel = ChatPanel(self, thread_id=thread_id or new_thread_id())
            panel.settings_requested.connect(
                lambda: self.open_settings(SettingsPane.LLM_TAB)
            )
            panel.settings_preset_requested.connect(
                lambda key: self.open_settings(SettingsPane.LLM_TAB, preset_key=key)
            )
            panel.goals_changed.connect(self._on_goals_changed)
            panel.busy_changed.connect(self._on_chat_busy_changed)
            return panel

        if kind == TASKS:
            from system_sl.frontend.gui.popup_windows import TasksWindow

            tasks_page = TasksWindow(
                parent=self,
                low_energy_button=self.low_energy_corner_button,
            )
            tasks_page.tasks_changed.connect(self._focus_tasks_tab)
            tasks_page.goals_changed.connect(self._on_goals_changed)
            return tasks_page

        if kind == GOALS:
            from system_sl.frontend.gui.popup_windows import GoalsManagerWindow

            goals_page = GoalsManagerWindow(parent=self)
            goals_page.goals_changed.connect(self._on_goals_changed)
            return goals_page

        if kind == INTEL:
            from system_sl.frontend.gui.intel_window import DailyIntelWindow

            intel_page = DailyIntelWindow(self.intel_service, parent=self)
            intel_page.tasks_requested.connect(self.open_tasks_window)
            intel_page.goals_requested.connect(self.open_goals_window)
            intel_page.settings_requested.connect(lambda: self.open_settings())
            intel_page.news_settings_requested.connect(
                lambda: self.open_settings(SettingsPane.NEWS_TAB)
            )
            return intel_page

        if kind == ACTIVITY:
            from system_sl.frontend.gui.activity_window import ActivityWindow

            activity_page = ActivityWindow(parent=self)
            activity_page.settings_requested.connect(lambda: self.open_settings())
            activity_page.tracking_changed.connect(
                self._on_activity_tracking_changed
            )
            return activity_page

        if kind == SETTINGS:
            pane = SettingsPane(self._general_settings(), self)
            pane.llm_saved.connect(self._on_llm_saved)
            pane.engine_saved.connect(self._on_goals_changed)
            pane.knowledge_saved.connect(self._on_knowledge_saved)
            pane.notification_saved.connect(self._on_notification_saved)
            pane.news_saved.connect(self._on_news_saved)
            pane.knowledge_run_requested.connect(self._on_knowledge_run_requested)
            pane.close_requested.connect(self._close_settings_tab)
            pane.set_llm_available(
                not any(p.is_busy() for p in self._all_chat_panels())
            )
            return pane

        raise ValueError(f"unknown tab kind: {kind!r}")

    def _on_llm_saved(self) -> None:
        """Settings changed the provider/model; refresh every Agent tab."""
        # Reset the process-wide agent/LLM caches even when no Agent tab is
        # open: save_config() refreshes config time, so stale caches would
        # otherwise survive for the next panel that gets opened.
        from system_sl.chatbot import reload_agent

        reload_agent()
        for panel in self._all_chat_panels():
            panel.reload_llm_settings(reload_global=False)

    def _close_settings_tab(self) -> None:
        """Close the embedded Settings tab when the LLM form's OK/Cancel is hit."""
        self.tab_workspace.close_page(SETTINGS)

    def _on_notification_saved(self) -> None:
        """Notification settings changed: apply them to the running notifier."""
        # The page persists to QSettings immediately, and a running controller
        # re-reads interval/enabled on every tick — but it can only do that
        # while it exists. Start it when reminders are switched on (matching
        # the old General-tab toggle, which fired immediately), stop it when
        # they are switched off, and retime an active timer at once so a
        # lengthened interval is not re-fired by the old one.
        controller = self.notifier_controller
        if load_notifications_enabled():
            if controller is None:
                self._start_notifier(notify_now=True)
            else:
                desired_ms = load_notification_interval_minutes() * 60000
                if controller.timer.interval() != desired_ms:
                    controller.timer.setInterval(desired_ms)
        elif controller is not None:
            self._stop_notifier()

    def _on_news_saved(self) -> None:
        """News preferences saved in Settings: refresh the Intel tab if open."""
        intel = self.intel_window
        if intel is not None:
            intel.on_preferences_applied()

    def _on_chat_busy_changed(self, _busy: bool) -> None:
        busy = any(p.is_busy() for p in self._all_chat_panels())
        pane = self.tab_workspace.get_page(SETTINGS)
        if pane is not None and hasattr(pane, "set_llm_available"):
            pane.set_llm_available(not busy)

    def _focus_tasks_tab(self) -> None:
        """Bring the Tasks pane forward when a task is added elsewhere."""
        if getattr(self, "tab_workspace", None) is not None:
            self.tab_workspace.open_or_focus(TASKS)

    def _new_agent_tab(self) -> None:
        """Reopen a closed feature tab, or focus the persistent Agent dock.

        Non-blocking: never opens a modal menu (would freeze offscreen tests and
        shortcuts). Kept for callers that still want the legacy behaviour;
        Ctrl+T uses :meth:`_toggle_agent_dock` so it can hide the dock too.
        """
        if self.tab_workspace._recently_closed:
            self._reopen_closed_tab()
        else:
            self._focus_agent_dock()

    def _reopen_closed_tab(self) -> None:
        """Reopen the most recently closed tab."""
        recently_closed = self.tab_workspace._recently_closed
        if recently_closed:
            entry = recently_closed.pop()
            self.tab_workspace._restore_entry(entry, detached=bool(entry.get("detached")))

    def _toggle_agent_dock(self) -> None:
        """Show/focus the Agent dock, or hide it when it is already visible."""
        if not hasattr(self, "agent_dock"):
            return
        if self.agent_dock.isHidden():
            self._focus_agent_dock()
        else:
            self._set_dock_visible(False, user_action=True)

    def _new_chat_in_dock(self) -> None:
        """Create a fresh chat conversation in the Agent dock."""
        self._set_dock_visible(True, user_action=True)
        self.agent_dock_panel._open_thread("")

    def _focus_agent_dock(self) -> None:
        """Focus the Agent dock and its input box."""
        self._set_dock_visible(True, user_action=True)
        self.agent_dock_panel.input_box.setFocus()
        self.raise_()
        self.activateWindow()

    def _close_current_tab(self) -> None:
        if not self.agent_dock.isHidden():
            self._set_dock_visible(False, user_action=True)
        elif self.tab_workspace.current_index() >= 0:
            self.tab_workspace.close_tab(self.tab_workspace.current_index())

    _DEFAULT_SPLITTER_RATIO = 0.30

    def _load_splitter_ratio(self) -> float:
        """Read the saved dock share, migrating legacy pixel sizes if needed."""
        raw = self.settings.value("splitter_ratio", None)
        ratio = None
        if raw is not None:
            try:
                ratio = float(raw)
            except (TypeError, ValueError):
                ratio = None
        if ratio is None:
            saved = self.settings.value("splitter_sizes", None)
            if saved:
                try:
                    parsed = [int(v) for v in saved]
                    if len(parsed) == 2 and sum(parsed) > 0:
                        ratio = parsed[1] / sum(parsed)
                except (TypeError, ValueError):
                    ratio = None
        if ratio is None or not (0.1 <= ratio <= 0.75):
            ratio = self._DEFAULT_SPLITTER_RATIO
        return ratio

    def _apply_splitter_sizes(self) -> None:
        """Apply the saved dock ratio to the current splitter width."""
        if not hasattr(self, "splitter"):
            return
        total = self.splitter.width()
        if total <= 0:
            return
        if hasattr(self, "agent_dock") and self.agent_dock.isHidden():
            self._applying_splitter_sizes = True
            try:
                self.splitter.setSizes([total, 0])
            finally:
                self._applying_splitter_sizes = False
            return
        dock_min = max(
            getattr(getattr(self, "agent_dock", None), "minimumWidth", lambda: 0)(),
            160,
        )
        workspace_min = getattr(
            getattr(self, "tab_workspace", None), "minimumWidth", lambda: 0
        )()
        dock_width = int(round(total * self._splitter_ratio))
        dock_width = max(dock_min, min(dock_width, max(dock_min, total - workspace_min)))
        workspace_width = max(0, total - dock_width)
        if workspace_width < workspace_min:
            workspace_width = min(workspace_min, total)
            dock_width = max(0, total - workspace_width)
        self._applying_splitter_sizes = True
        try:
            self.splitter.setSizes([workspace_width, dock_width])
        finally:
            self._applying_splitter_sizes = False

    def _save_splitter_sizes(self, *_args) -> None:
        if (
            getattr(self, "_applying_splitter_sizes", False)
            or not hasattr(self, "splitter")
            or self.agent_dock.isHidden()
        ):
            return
        sizes = list(self.splitter.sizes())
        if len(sizes) == 2 and sum(sizes) > 0:
            self._splitter_ratio = sizes[1] / sum(sizes)
        self.settings.setValue("splitter_ratio", float(self._splitter_ratio))
        self.settings.setValue("splitter_sizes", sizes)
        self.settings.sync()

    # ----- Agent dock visibility -----

    def _sync_dock_toggle_chrome(self, visible: bool) -> None:
        """Match the single corner toggle to the dock's visibility."""
        button = getattr(self, "dock_corner_toggle", None)
        if not isinstance(button, QPushButton):
            return
        label = "Hide Agent" if visible else "Show Agent"
        # Mirror the left sidebar's chevrons: » collapses the right-hand dock,
        # « expands it back into the window.
        icon_name = "sidebar_expand" if visible else "sidebar_collapse"
        button.setText("")
        button.setIcon(get_icon(icon_name))
        button.setToolTip(label)
        button.setAccessibleName(label)
        # The corner widget must stay pinned in the chrome even while the
        # dock itself is hidden; never let a reparent/layout change hide it.
        button.show()

    def _on_dock_toggle_clicked(self, *_args) -> None:
        """Flip the dock from the single top-right toggle."""
        if not hasattr(self, "agent_dock"):
            return
        self._set_dock_visible(self.agent_dock.isHidden(), user_action=True)

    def _sync_corner_controls(self, *_args) -> None:
        """Show the Low-Energy pill in the corner row only on the Tasks tab."""
        page = self.tab_workspace.tabs.currentWidget()
        is_tasks = (
            page is not None
            and not getattr(page, "is_placeholder", False)
            and getattr(page, "low_energy_button", None)
            is self.low_energy_corner_button
        )
        self.low_energy_corner_button.setVisible(is_tasks)

    def _set_dock_visible(self, visible: bool, *, user_action: bool) -> None:
        """The single place that mutates Agent-dock visibility.

        Keeps the dock widget, the user-collapsed preference (QSettings), the
        narrow-window restore bookkeeping, both Hide/Show Agent buttons and
        the splitter sizes in agreement. ``user_action`` marks a deliberate
        toggle (button click, Ctrl+T/Ctrl+W, restored preference) so it is
        persisted, while the narrow-window auto-collapse/restore passes
        ``user_action=False`` and leaves the saved preference alone. Hiding or
        showing the dock never touches the chat panel, so a streaming reply
        keeps running undisturbed.
        """
        if user_action:
            self._agent_dock_user_collapsed = not visible
            self.settings.setValue("agent_dock_collapsed", not visible)
            self.settings.sync()
            if not visible:
                self._dock_auto_collapsed = False
        self.agent_dock.setHidden(not visible)
        self._sync_dock_toggle_chrome(visible)
        if visible:
            self._dock_auto_collapsed = False
            self._apply_splitter_sizes()

    @staticmethod
    def _band_transition(
        width: int, was_narrow: bool, collapse_below: int, restore_at: int
    ) -> bool:
        if width < collapse_below:
            return True
        if width >= restore_at:
            return False
        return was_narrow

    def _apply_responsive_layout(self) -> None:
        """Collapse the shell's side panels as the window gets narrow.

        The dock and sidebar collapse independently (with hysteresis) so the
        central workspace always has room. Automatic collapses are never
        persisted; widening the window restores what the user had open.
        """
        if getattr(self, "_in_responsive_layout", False):
            return
        if not hasattr(self, "agent_dock") or self.isMinimized():
            return
        self._in_responsive_layout = True
        try:
            width = self.width()
            narrow_dock = self._band_transition(
                width, self._narrow_dock, DOCK_COLLAPSE_WIDTH, DOCK_RESTORE_WIDTH
            )
            if narrow_dock != self._narrow_dock:
                self._narrow_dock = narrow_dock
                if narrow_dock:
                    if (
                        not self.agent_dock.isHidden()
                        and not self._agent_dock_user_collapsed
                    ):
                        self._dock_auto_collapsed = True
                        self._set_dock_visible(False, user_action=False)
                else:
                    if (
                        self._dock_auto_collapsed
                        and not self._agent_dock_user_collapsed
                        and self.agent_dock.isHidden()
                    ):
                        self._set_dock_visible(True, user_action=False)
                    self._dock_auto_collapsed = False

            if hasattr(self, "_sidebar"):
                narrow_sidebar = self._band_transition(
                    width,
                    self._narrow_sidebar,
                    SIDEBAR_COLLAPSE_WIDTH,
                    SIDEBAR_RESTORE_WIDTH,
                )
                if narrow_sidebar != self._narrow_sidebar:
                    self._narrow_sidebar = narrow_sidebar
                    if narrow_sidebar:
                        if (
                            not self.sidebar_collapsed
                            and not self._sidebar_narrow_override
                            and not self._sidebar_auto_collapsed
                        ):
                            self._sidebar_auto_collapsed = True
                            self._apply_sidebar_state(animate=False)
                    else:
                        self._sidebar_narrow_override = False
                        if self._sidebar_auto_collapsed:
                            self._sidebar_auto_collapsed = False
                            self._apply_sidebar_state(animate=False)

            if not self.agent_dock.isHidden():
                self._apply_splitter_sizes()
        finally:
            self._in_responsive_layout = False

    def resizeEvent(self, event) -> None:
        """Keep the shell proportional as the main window is resized."""
        super().resizeEvent(event)
        self._apply_responsive_layout()

    def _build_general_settings_page(self) -> QWidget:
        """Build the Settings window's General tab."""
        self.activitywatch_check = QCheckBox("ActivityWatch Tracking")
        # The support probe scans processes (a few hundred ms), so the checkbox
        # starts from the cheap provider preference. The support-probe worker
        # started below (_apply_activitywatch_support) then applies the same
        # supported/enabled/tooltip rules the synchronous probe would.
        self.activitywatch_check.setChecked(get_provider().is_enabled())
        self.activitywatch_check.setToolTip(
            "Track active window and AFK time locally in the background.\n"
            "Continues running even when THE SYSTEM window is closed, and starts "
            "at login until you explicitly turn this off."
        )
        self.activitywatch_check.toggled.connect(self._toggle_activitywatch)

        aw_initial_provider = get_provider()
        self.aw_mode_combo = QComboBox()
        self.aw_mode_combo.setMinimumWidth(170)
        self.aw_mode_combo.setCursor(Qt.PointingHandCursor)
        self.aw_mode_combo.addItem("Managed (install and run for me)", MODE_MANAGED)
        self.aw_mode_combo.addItem("External (my own server)", MODE_EXTERNAL)
        self.aw_mode_combo.addItem("Off", MODE_OFF)
        aw_mode_index = self.aw_mode_combo.findData(aw_initial_provider.mode)
        if aw_mode_index >= 0:
            self.aw_mode_combo.setCurrentIndex(aw_mode_index)
        self.aw_mode_combo.setToolTip(
            "Managed: THE SYSTEM downloads, runs and updates ActivityWatch for you. "
            "External: talks to an ActivityWatch server you run yourself. "
            "Off: tracking disabled."
        )
        self.aw_mode_combo.currentIndexChanged.connect(self._on_aw_mode_changed)

        self.aw_url_field = QLineEdit(
            getattr(aw_initial_provider, "base_url", "") or DEFAULT_EXTERNAL_URL
        )
        self.aw_url_field.setPlaceholderText(DEFAULT_EXTERNAL_URL)
        self.aw_url_field.setToolTip(
            "Address of your own ActivityWatch server (external mode only)."
        )
        self.aw_url_field.editingFinished.connect(self._on_aw_url_edited)

        aw_mode_row = QWidget()
        aw_mode_layout = QHBoxLayout(aw_mode_row)
        aw_mode_layout.setContentsMargins(0, 0, 0, 0)
        aw_mode_layout.setSpacing(8)
        aw_mode_layout.addWidget(QLabel("Source"))
        aw_mode_layout.addWidget(self.aw_mode_combo)

        self.aw_url_row = QWidget()
        aw_url_layout = QHBoxLayout(self.aw_url_row)
        aw_url_layout.setContentsMargins(0, 0, 0, 0)
        aw_url_layout.setSpacing(8)
        aw_url_layout.addWidget(QLabel("Server"))
        aw_url_layout.addWidget(self.aw_url_field)
        self.aw_url_row.setVisible(aw_initial_provider.mode == MODE_EXTERNAL)

        self.break_combo = QComboBox()
        self.break_combo.setMinimumWidth(170)
        self.break_combo.setCursor(Qt.PointingHandCursor)
        current_break = configured_break_minutes()
        for minutes in sorted({5, 10, 15, 20, 30, current_break}):
            self.break_combo.addItem(f"Break after {minutes} min", minutes)
        break_index = self.break_combo.findData(current_break)
        if break_index >= 0:
            self.break_combo.setCurrentIndex(break_index)
        self.break_combo.setToolTip(
            "How long a pause has to last before it counts as a break.\n"
            "Shorter gaps stay inside the same focus session, so quick "
            "checks of another window do not shatter the day."
        )
        self.break_combo.currentIndexChanged.connect(
            self._on_break_threshold_changed
        )

        self._start_activity_support_probe()

        break_row = QWidget()
        break_layout = QHBoxLayout(break_row)
        break_layout.setContentsMargins(0, 0, 0, 0)
        break_layout.setSpacing(8)
        break_layout.addWidget(QLabel("Break threshold"))
        break_layout.addWidget(self.break_combo)

        # Web search backend picker: built-in DDGS or a local SearXNG
        # instance. Selecting SearXNG probes for an existing instance first;
        # otherwise it installs/starts the managed Docker stack in the
        # background (Linux + Docker Compose only).
        from system_sl.chatbot import load_config

        try:
            ws_config = load_config(include_secret=False)
            ws_backend = ws_config.web_search_backend
            ws_url = ws_config.searxng_url
            ws_enabled = bool(ws_config.web_search_enabled)
        except Exception:
            ws_backend, ws_url, ws_enabled = "ddgs", "", True

        self.web_search_toggle = QCheckBox("Allow live web search")
        self.web_search_toggle.setChecked(ws_enabled)
        self.web_search_toggle.setToolTip(
            "Let the AI search the live web for current facts when needed.\n"
            "Turn off to keep every conversation offline-only: the web search\n"
            "and page-fetch tools are removed from the model."
        )
        self.web_search_toggle.toggled.connect(self._toggle_web_search)

        self.knowledge_folder_toggle = QCheckBox("Allow knowledge folder access")
        try:
            self.knowledge_folder_toggle.setChecked(
                bool(getattr(ws_config, "knowledge_folder_enabled", False))
            )
        except Exception:
            pass
        self.knowledge_folder_toggle.setToolTip(
            "Let the AI list and read notes in your single knowledge folder "
            "(~/Documents/System-SL/knowledge).\n"
            "Writes and edits still need your Yes in the confirmation bar "
            "before anything changes. The AI cannot access any other folder."
        )
        self.knowledge_folder_toggle.toggled.connect(self._toggle_knowledge_folder)

        self.web_search_combo = QComboBox()
        self.web_search_combo.setMinimumWidth(170)
        self.web_search_combo.setCursor(Qt.PointingHandCursor)
        self.web_search_combo.addItem("DDGS (built-in)", "ddgs")
        self.web_search_combo.addItem("SearXNG (local, Docker)", "searxng")
        ws_index = self.web_search_combo.findData(ws_backend)
        if ws_index >= 0:
            self.web_search_combo.setCurrentIndex(ws_index)
        self.web_search_combo.setToolTip(
            "DDGS: built-in metasearch library (no setup, queries go to public search engines).\n"
            "SearXNG: a local instance queried over its JSON API. If one is already "
            "running it is used; otherwise THE SYSTEM can install and run a managed "
            "Docker stack on Linux. SearXNG is strict: no DDGS fallback when it is down."
        )
        self.web_search_combo.currentIndexChanged.connect(
            self._on_web_search_backend_changed
        )

        web_search_row = QWidget()
        web_search_layout = QHBoxLayout(web_search_row)
        web_search_layout.setContentsMargins(0, 0, 0, 0)
        web_search_layout.setSpacing(8)
        web_search_layout.addWidget(QLabel("Search engine"))
        web_search_layout.addWidget(self.web_search_combo)

        self.web_search_status = QLabel("")
        self.web_search_status.setWordWrap(True)
        self.web_search_status.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum
        )
        self.web_search_status.setVisible(False)

        if ws_backend == "searxng":
            self._set_searxng_status_text(f"Checking SearXNG at {ws_url}...")
            self._start_searxng_status_probe(ws_url)

        # Theme picker: Ember & Steel, Light, Dark or Dynamic.
        self.theme_combo = QComboBox()
        self.theme_combo.setMinimumWidth(170)
        self.theme_combo.setCursor(Qt.PointingHandCursor)
        for mode in THEME_MODES:
            self.theme_combo.addItem(THEME_MODE_LABELS[mode], mode)
        self.theme_combo.setToolTip(
            "Ember & Steel is the built-in artwork-inspired dark palette.\n"
            "Dark is a softer charcoal palette.\n"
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

        from system_sl.frontend.gui.theme_preview import ThemeModeCards, ThemePreview

        self.theme_mode_cards = ThemeModeCards(self.theme_manager)
        self.theme_preview = ThemePreview(
            self.theme_manager, button_height=SIDEBAR_BUTTON_SIZE
        )

        self.reduce_motion_check = QCheckBox("Reduce motion")
        self.reduce_motion_check.setChecked(
            self.settings.value("reduce_motion", False, type=bool)
        )
        self.reduce_motion_check.setToolTip(
            "Turn off interface animations. Automatically enabled in "
            "reduced-motion desktop environments."
        )
        self.reduce_motion_check.toggled.connect(self._toggle_reduce_motion)

        self.transparency_slider = QSlider(Qt.Orientation.Horizontal)
        self.transparency_slider.setRange(MIN_TRANSPARENCY, MAX_TRANSPARENCY)
        self.transparency_slider.setSingleStep(TRANSPARENCY_STEP)
        self.transparency_slider.setPageStep(TRANSPARENCY_STEP * 2)
        self.transparency_slider.setTickInterval(10)
        self.transparency_slider.setTickPosition(QSlider.TickPosition.TicksBelow)
        self.transparency_slider.setMinimumWidth(180)
        self.transparency_slider.setCursor(Qt.CursorShape.PointingHandCursor)
        self.transparency_slider.setToolTip(transparency_tooltip())
        self.transparency_slider.setAccessibleName("Window transparency")
        self.transparency_slider.setValue(load_transparency(self.settings))
        self.transparency_value_label = QLabel()
        self.transparency_value_label.setMinimumWidth(38)
        self.transparency_value_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        self._update_transparency_label(self.transparency_slider.value())
        self.transparency_slider.valueChanged.connect(
            self._on_transparency_changed
        )
        self.transparency_row = QWidget()
        transparency_layout = QHBoxLayout(self.transparency_row)
        transparency_layout.setContentsMargins(0, 0, 0, 0)
        transparency_layout.setSpacing(8)
        transparency_layout.addWidget(QLabel("Window transparency"))
        transparency_layout.addWidget(self.transparency_slider)
        transparency_layout.addWidget(self.transparency_value_label)

        self.profile_button = QPushButton("Manage Goals")
        self.profile_button.setIcon(get_icon("goals"))
        self.profile_button.clicked.connect(self._edit_goals_from_settings)

        self.restore_tabs_check = QCheckBox("Restore open tabs at startup")
        self.restore_tabs_check.setChecked(
            self.settings.value(RESTORE_TABS_KEY, RESTORE_TABS_DEFAULT, type=bool)
        )
        self.restore_tabs_check.setToolTip(
            "Reopen the tabs and chat conversations that were open when the app "
            "last closed. Turn off to start each launch with one fresh Agent tab."
        )
        self.restore_tabs_check.toggled.connect(self._toggle_restore_tabs)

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

        self.check_updates_btn = QPushButton(tr("Check for Updates"))
        self.check_updates_btn.setIcon(get_icon("refresh"))
        self.check_updates_btn.setToolTip(
            "Check GitHub for a new version and prompt before downloading it."
        )
        self.check_updates_btn.clicked.connect(self._manual_check_for_updates)

        self.install_desktop_btn = QPushButton("Install App")
        self.install_desktop_btn.setIcon(get_icon("install"))
        self.install_desktop_btn.clicked.connect(self.install_desktop_shortcut)

        self.about_button = QPushButton("About")
        self.about_button.setIcon(get_icon("info"))
        self.about_button.clicked.connect(self.show_about_dialog)

        self.tour_button = QPushButton("Replay Guided Tour")
        self.tour_button.setToolTip("Walk through every feature again, step by step")
        self.tour_button.clicked.connect(self.start_guided_tour)

        self.reset_settings_btn = QPushButton(tr("Reset Settings"))
        self.reset_settings_btn.setIcon(get_icon("refresh"))
        self.reset_settings_btn.clicked.connect(self._reset_all_settings)

        page = QWidget()
        page_layout = QVBoxLayout(page)
        page_layout.setSpacing(SIDEBAR_SPACING)
        # Keep each widget's own height when the window is small; the settings
        # pane puts this page in a scroll area so nothing overlaps or clips.
        page_layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)

        sections = (
            ("ActivityWatch", (self.activitywatch_check, aw_mode_row, self.aw_url_row, break_row)),
            (
                "Web Search",
                (
                    self.web_search_toggle,
                    web_search_row,
                    self.web_search_status,
                    self.knowledge_folder_toggle,
                ),
            ),
            (
                "Appearance",
                (
                    self.theme_mode_cards,
                    self.theme_combo,
                    self.theme_preview,
                    self.reduce_motion_check,
                    self.transparency_row,
                    self.theme_status,
                ),
            ),
            ("Player", (self.profile_button,)),
            (
                "App",
                (
                    self.restore_tabs_check,
                    self.close_to_tray_toggle,
                    self.auto_update_check,
                    self.check_updates_btn,
                    self.google_sync_toggle,
                    self.install_desktop_btn,
                    self.about_button,
                    self.tour_button,
                    self.reset_settings_btn,
                ),
            ),
        )
        for index, (title, widgets) in enumerate(sections):
            if index:
                page_layout.addSpacing(SETTINGS_SECTION_GAP)
            heading = QLabel(title)
            heading.setObjectName("settingsHeading")
            heading.setSizePolicy(
                QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed
            )
            page_layout.addWidget(heading)
            for widget in widgets:
                if isinstance(widget, QPushButton):
                    widget.setMinimumHeight(SIDEBAR_BUTTON_SIZE)
                    widget.setCursor(Qt.PointingHandCursor)
                    # Buttons stay compact and left-aligned.
                    page_layout.addWidget(
                        widget, alignment=Qt.AlignmentFlag.AlignLeft
                    )
                    continue
                if isinstance(widget, QLabel) and widget.wordWrap():
                    # Aligning a wrapped label left makes it take its natural
                    # single-line width, which clips in the non-horizontal
                    # scroll area. Let it fill the viewport and wrap instead.
                    widget.setMinimumWidth(0)
                    widget.setSizePolicy(
                        QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum
                    )
                page_layout.addWidget(widget)
        page_layout.addStretch(1)

        self.install_desktop_btn.setVisible(bool(os.environ.get("APPIMAGE")))

        return page

    def _start_activity_support_probe(self) -> None:
        """Refine the ActivityWatch controls once the slow probe returns."""
        self._activity_support_thread = None
        worker = _ActivitySupportWorker()
        worker.finished.connect(self._apply_activitywatch_support)
        thread = new_worker_thread(worker)
        # Keep a reference for the window's lifetime; the worker registry also
        # holds it until it finishes.
        self._activity_support_thread = thread
        thread.start()

    def _apply_activitywatch_support(self, support, status) -> None:
        """Apply the deferred ActivityWatch probe to the Settings controls."""
        if support is None or not hasattr(self, "activitywatch_check"):
            return
        tooltip = (
            "Track active window and AFK time locally in the background.\n"
            "Continues running even when THE SYSTEM window is closed, and starts "
            "at login until you explicitly turn this off."
        )
        if not support.supported:
            self.activitywatch_check.blockSignals(True)
            self.activitywatch_check.setChecked(False)
            self.activitywatch_check.blockSignals(False)
            self.activitywatch_check.setEnabled(False)
            if hasattr(self, "break_combo"):
                self.break_combo.setEnabled(False)
            if hasattr(self, "aw_mode_combo"):
                self.aw_mode_combo.setEnabled(False)
            if hasattr(self, "aw_url_field"):
                self.aw_url_field.setEnabled(False)
            tooltip += f"\n\nUnavailable: {support.reason}"
        else:
            self.activitywatch_check.setChecked(get_provider().is_enabled())
            if status and status.get("port"):
                tooltip += (
                    f"\n\nLocal port: {status['port']}"
                    f"\nAutostart: {status.get('autostart', 'unknown')}"
                )
        self.activitywatch_check.setToolTip(tooltip)

    def _set_searxng_status_text(self, text: str, visible: bool = True) -> None:
        """Show or hide the small status line under the search picker."""
        if not hasattr(self, "web_search_status"):
            return
        self.web_search_status.setText(text)
        self.web_search_status.setVisible(bool(visible and text))

    def _start_searxng_status_probe(self, url: str) -> None:
        """Refresh the status line without blocking the settings page."""
        worker = _SearxngInspectWorker(url)
        worker.finished.connect(self._on_searxng_status_probed)
        self._searxng_status_worker = worker
        new_worker_thread(worker).start()

    def _on_searxng_status_probed(self, status) -> None:
        if self.sender() is not self._searxng_status_worker:
            return
        self._searxng_status_worker = None
        try:
            from system_sl.chatbot import load_config

            selected = load_config(include_secret=False).web_search_backend
        except Exception:
            selected = "ddgs"
        if selected != "searxng":
            return
        self._apply_searxng_status(status)

    def _apply_searxng_status(self, status) -> None:
        if status is None:
            self._set_searxng_status_text("Could not check SearXNG.")
            return
        if status.state == "ok":
            if status.managed_installed and status.managed_url == status.url:
                text = f"SearXNG is running at {status.url} (managed by THE SYSTEM)."
            else:
                text = f"Using existing SearXNG at {status.url}."
        elif status.state == "json_disabled":
            text = (
                f"SearXNG is running at {status.url}, but its JSON output format is "
                "disabled. Enable 'json' under search.formats in settings.yml and "
                "restart SearXNG."
            )
        elif status.state == "unreachable":
            if status.managed_installed and status.managed_url == status.url:
                text = f"SearXNG is installed but not running at {status.url}."
            elif status.docker:
                text = f"SearXNG is not running at {status.url}."
            else:
                text = (
                    "SearXNG is not installed. Installing it requires Linux and "
                    "Docker with the Compose plugin."
                )
        elif status.state == "port_in_use":
            text = f"Another service is using {status.url}."
        else:
            text = status.detail or "SearXNG is unavailable."
        self._set_searxng_status_text(text)

    def _revert_web_search_combo(self, backend: str) -> None:
        self._searxng_combo_guard = True
        index = self.web_search_combo.findData(backend)
        if index >= 0:
            self.web_search_combo.setCurrentIndex(index)
        self._searxng_combo_guard = False

    def _toggle_web_search(self, checked: bool) -> None:
        """Persist the web-search setting and refresh every Agent tab."""
        from system_sl.chatbot import load_config, reload_agent, save_config

        try:
            config = load_config()
        except Exception as exc:
            show_toast(self, f"Could not read settings: {exc}", level="warning", title="Web search")
            self._revert_web_search_toggle(not checked)
            return
        if config.web_search_enabled == checked:
            return
        config.web_search_enabled = checked
        try:
            save_config(config)
        except Exception as exc:
            show_toast(self, f"Could not save settings: {exc}", level="warning", title="Web search")
            self._revert_web_search_toggle(not checked)
            return

        panels = self.tab_workspace.chat_panels()
        for index, panel in enumerate(panels):
            # One global agent reload is enough; the other tabs only need to
            # drop the session built with the previous tool set.
            panel.reload_tool_settings(reload_global=index == 0)
        if not panels:
            run_in_background(reload_agent)

    def _revert_web_search_toggle(self, checked: bool) -> None:
        self.web_search_toggle.blockSignals(True)
        self.web_search_toggle.setChecked(checked)
        self.web_search_toggle.blockSignals(False)

    def _toggle_knowledge_folder(self, checked: bool) -> None:
        """Persist knowledge-folder access and refresh every Agent tab."""
        from system_sl.chatbot import load_config, reload_agent, save_config

        try:
            config = load_config()
        except Exception as exc:
            show_toast(self, f"Could not read settings: {exc}", level="warning", title="Knowledge folder")
            self._revert_knowledge_folder_toggle(not checked)
            return
        if bool(getattr(config, "knowledge_folder_enabled", False)) == checked:
            return
        config.knowledge_folder_enabled = checked
        try:
            save_config(config)
        except Exception as exc:
            show_toast(self, f"Could not save settings: {exc}", level="warning", title="Knowledge folder")
            self._revert_knowledge_folder_toggle(not checked)
            return

        panels = self.tab_workspace.chat_panels()
        for index, panel in enumerate(panels):
            panel.reload_tool_settings(reload_global=index == 0)
        if not panels:
            run_in_background(reload_agent)

    def _revert_knowledge_folder_toggle(self, checked: bool) -> None:
        self.knowledge_folder_toggle.blockSignals(True)
        self.knowledge_folder_toggle.setChecked(checked)
        self.knowledge_folder_toggle.blockSignals(False)

    def _on_web_search_backend_changed(self, _index: int) -> None:
        if self._searxng_combo_guard:
            return
        from system_sl.chatbot import load_config, save_config

        try:
            config = load_config()
        except Exception as exc:
            show_toast(self, f"Could not read settings: {exc}", level="warning", title="Web search")
            self._revert_web_search_combo("ddgs")
            return

        selected = self.web_search_combo.currentData()
        if selected == "ddgs":
            if config.web_search_backend != "ddgs":
                config.web_search_backend = "ddgs"
                save_config(config)
            self._set_searxng_status_text("", visible=False)
            return
        if selected != "searxng":
            return

        url = config.searxng_url
        self.web_search_combo.setEnabled(False)
        self._set_searxng_status_text(f"Checking SearXNG at {url}...")
        worker = _SearxngInspectWorker(url)
        worker.finished.connect(self._on_searxng_select_probed)
        self._searxng_select_worker = worker
        new_worker_thread(worker).start()

    def _on_searxng_select_probed(self, status) -> None:
        if self.sender() is not self._searxng_select_worker:
            return
        self._searxng_select_worker = None
        self.web_search_combo.setEnabled(True)
        from system_sl.chatbot import load_config, save_config
        from system_sl.services import searxng as searxng_service

        try:
            config = load_config()
        except Exception as exc:
            show_toast(self, f"Could not read settings: {exc}", level="warning", title="Web search")
            self._revert_web_search_combo("ddgs")
            return

        if status is None:
            self._revert_web_search_combo("ddgs")
            self._set_searxng_status_text("Could not check SearXNG.")
            return

        if status.state == "ok":
            if config.web_search_backend != "searxng" or config.searxng_url != status.url:
                config.web_search_backend = "searxng"
                config.searxng_url = status.url
                try:
                    save_config(config)
                except Exception as exc:
                    self._revert_web_search_combo("ddgs")
                    self._set_searxng_status_text(f"Could not save settings: {exc}")
                    show_toast(self, f"Could not save settings: {exc}", level="warning", title="Web search")
                    return
            self._apply_searxng_status(status)
            return

        if status.state == "json_disabled":
            self._revert_web_search_combo("ddgs")
            self._set_searxng_status_text(
                status.detail or "SearXNG needs JSON output enabled."
            )
            show_toast(
                self,
                f"SearXNG at {status.url} has JSON output disabled. Enable 'json' "
                "under search.formats in settings.yml and restart it.",
                level="warning",
                title="SearXNG needs JSON output",
            )
            return

        if status.state == "port_in_use":
            self._revert_web_search_combo("ddgs")
            self._set_searxng_status_text(
                status.detail or f"{status.url} is in use by another service."
            )
            show_toast(
                self,
                f"Something else is already using {status.url}. Free the port and retry.",
                level="warning",
                title="SearXNG unavailable",
            )
            return

        if status.state != "unreachable":
            self._revert_web_search_combo("ddgs")
            self._set_searxng_status_text(status.detail or "SearXNG is unavailable.")
            show_toast(
                self,
                status.detail or f"Could not use SearXNG at {status.url}.",
                level="warning",
                title="SearXNG unavailable",
            )
            return

        # Nothing is listening at the configured URL.
        if (
            status.managed_installed
            and status.managed_url
            and status.managed_url == status.url
        ):
            self._begin_searxng_action("start", status.url)
            return

        if status.url != searxng_service.DEFAULT_URL:
            self._revert_web_search_combo("ddgs")
            message = f"No SearXNG instance answered at {status.url}."
            if status.managed_installed and status.managed_url:
                message += f" The managed install is configured at {status.managed_url}."
            self._set_searxng_status_text(message)
            show_toast(self, message, level="warning", title="SearXNG unavailable")
            return

        if not status.docker:
            self._revert_web_search_combo("ddgs")
            message = (
                "SearXNG is not running, and installing it requires Linux and "
                "Docker with the Compose plugin. Install Docker, then select "
                "SearXNG again."
            )
            self._set_searxng_status_text(message)
            show_toast(self, message, level="warning", title="SearXNG unavailable")
            return

        answer = QMessageBox.question(
            self,
            "Install SearXNG?",
            "No SearXNG instance answered at "
            f"{status.url}.\n\n"
            "THE SYSTEM can install a managed SearXNG Docker stack (~400 MB image "
            "download, stored under your user data directory). It runs in the "
            "background, starts at boot, and becomes the strict search backend "
            "(no DDGS fallback).\n\nInstall it now?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self._begin_searxng_action("install", status.url)
            return
        self._revert_web_search_combo("ddgs")
        self._set_searxng_status_text("SearXNG is not installed.")

    def _begin_searxng_action(self, action: str, url: str) -> None:
        """Run install/start in the background without blocking the window."""
        manager = get_background_task_manager()
        job_id = "searxng-action"
        if manager.is_running(job_id):
            show_toast(self, "SearXNG setup is already running.", level="info", title="SearXNG")
            return
        self.web_search_combo.setEnabled(False)
        label = "Installing SearXNG" if action == "install" else "Starting SearXNG"
        initial = "Downloading SearXNG…" if action == "install" else "Starting SearXNG…"

        def _job(ctx):
            from system_sl.services import searxng

            if action == "install":
                return searxng.install_searxng(
                    progress_cb=ctx.report_status,
                    cancel_event=ctx.cancel_event,
                )
            return searxng.start_managed(
                progress_cb=ctx.report_status,
                cancel_event=ctx.cancel_event,
            )

        started = manager.start_job(
            job_id,
            label,
            _job,
            kind="install",
            status_text=initial,
            cancellable=True,
            on_done=self._on_searxng_action_finished,
            on_error=self._on_searxng_action_failed,
        )
        if not started:
            self.web_search_combo.setEnabled(True)

    def _on_searxng_action_finished(self, url: str) -> None:
        if hasattr(self, "web_search_combo"):
            self.web_search_combo.setEnabled(True)
        from system_sl.chatbot import load_config, save_config

        try:
            config = load_config()
            config.web_search_backend = "searxng"
            config.searxng_url = url
            save_config(config)
        except Exception as exc:
            self._revert_web_search_combo("ddgs")
            self._set_searxng_status_text(
                f"SearXNG is running at {url}, but saving the setting failed: {exc}"
            )
            show_toast(
                self,
                f"SearXNG is running at {url}, but saving the setting failed: {exc}",
                level="warning",
                title="SearXNG",
            )
            return
        self._searxng_combo_guard = True
        index = self.web_search_combo.findData("searxng")
        if index >= 0:
            self.web_search_combo.setCurrentIndex(index)
        self._searxng_combo_guard = False
        self._set_searxng_status_text(
            f"SearXNG is running at {url} (managed by THE SYSTEM)."
        )
        show_toast(
            self,
            f"SearXNG is running at {url} as the strict search backend.",
            level="success",
            title="SearXNG ready",
        )

    def _on_searxng_action_failed(self, message: str, cancelled: bool = False) -> None:
        if hasattr(self, "web_search_combo"):
            self.web_search_combo.setEnabled(True)
        self._revert_web_search_combo("ddgs")
        if cancelled or "cancel" in message.lower():
            self._set_searxng_status_text("SearXNG setup was cancelled.")
            self.notify("SearXNG setup was cancelled; DDGS remains selected.")
        else:
            self._set_searxng_status_text(message)
            show_toast(self, message, level="error", title="SearXNG setup failed")

    def _auto_heal_searxng(self) -> None:
        """Start the managed stack in the background when SearXNG is saved."""
        if getattr(self, "_shutting_down", False):
            return
        try:
            from system_sl.chatbot import load_config

            config = load_config(include_secret=False)
        except Exception:
            return
        if config.web_search_backend != "searxng":
            return
        from system_sl.services import searxng as searxng_service

        if not searxng_service.is_installed():
            return
        if searxng_service.normalize_url(config.searxng_url) != searxng_service.managed_url():
            return
        worker = _SearxngHealWorker(config.searxng_url)
        worker.finished.connect(self._on_searxng_heal_finished)
        self._searxng_heal_worker = worker
        new_worker_thread(worker).start()

    def _on_searxng_heal_finished(self, ok: bool) -> None:
        if self.sender() is not self._searxng_heal_worker:
            return
        self._searxng_heal_worker = None
        if not ok:
            return
        try:
            from system_sl.chatbot import load_config

            selected = load_config(include_secret=False).web_search_backend
        except Exception:
            selected = "ddgs"
        if selected != "searxng":
            return
        if hasattr(self, "web_search_combo") and self.web_search_combo.currentData() == "searxng":
            url = self._saved_searxng_url()
            if url:
                self._start_searxng_status_probe(url)

    def _saved_searxng_url(self) -> str:
        try:
            from system_sl.chatbot import load_config

            return load_config(include_secret=False).searxng_url
        except Exception:
            return ""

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

        self.settings.clear()

        def _cleanup_files_and_secrets() -> None:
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

            for secret in (
                secure_storage.SECRET_LLM_API_KEY,
                secure_storage.SECRET_GOOGLE_TOKEN,
            ):
                try:
                    secure_storage.delete_secret(secret)
                except Exception:
                    logger.warning("could not clear %s", secret, exc_info=True)

        def _after_reset(_res=None) -> None:
            self.notifications_check.setChecked(load_notifications_enabled())
            self.activitywatch_check.setChecked(get_provider().is_enabled())
            self.auto_update_check.setChecked(load_auto_update_preference())
            self.google_sync_toggle.setChecked(False)
            self.close_to_tray_enabled = False
            self.close_to_tray_toggle.setChecked(False)
            self.restore_tabs_check.setChecked(RESTORE_TABS_DEFAULT)
            if hasattr(self, "transparency_slider"):
                self.transparency_slider.blockSignals(True)
                self.transparency_slider.setValue(DEFAULT_TRANSPARENCY)
                self.transparency_slider.blockSignals(False)
                self._update_transparency_label(DEFAULT_TRANSPARENCY)
            apply_window_transparency(self, DEFAULT_TRANSPARENCY)
            if hasattr(self, "web_search_combo"):
                self._revert_web_search_combo("ddgs")
                self._set_searxng_status_text("", visible=False)
            self.notify(
                tr(
                    "Settings reset to defaults. Restart the app to apply "
                    "theme and chat provider changes."
                ),
                duration_ms=3500,
            )

        run_in_background(_cleanup_files_and_secrets, on_result=_after_reset)

    def open_settings(
        self, tab: int = SettingsPane.GENERAL_TAB, *, preset_key: str | None = None
    ) -> None:
        """Focus the Settings tab (and optionally the LLM page within it)."""
        self.tab_workspace.open_or_focus(SETTINGS, settings_tab=tab)
        if preset_key:
            pane = self.tab_workspace.get_page(SETTINGS)
            if pane is not None and hasattr(pane, "select_llm_preset"):
                pane.select_llm_preset(preset_key)
            self.raise_()
            self.activateWindow()

    def _edit_goals_from_settings(self) -> None:
        self.open_goals_window()

    def _effective_sidebar_collapsed(self) -> bool:
        return bool(self.sidebar_collapsed or self._sidebar_auto_collapsed)

    def _toggle_sidebar(self) -> None:
        self.sidebar_collapsed = not self._effective_sidebar_collapsed()
        self.settings.setValue("sidebar_collapsed", self.sidebar_collapsed)
        self.settings.sync()
        # A deliberate toggle takes over from the responsive auto-collapse: if
        # the player expands the sidebar in a narrow window, keep it open until
        # the window crosses a breakpoint again.
        self._sidebar_auto_collapsed = False
        self._sidebar_narrow_override = not self.sidebar_collapsed
        self._apply_sidebar_state()

    def _apply_sidebar_state(self, *, animate: bool = True) -> None:
        """Show the full sidebar, or shrink it to a rail of icon buttons."""
        collapsed = self._effective_sidebar_collapsed()
        self._update_profile_hint()

        for button, label in self._sidebar_labels.items():
            self._set_sidebar_button_label(button, label)
        # Collapsed rail is icon-only: centre each icon instead of keeping the
        # left-aligned text padding, otherwise icons sit left of the card centre.
        for widget in (*self._sidebar_labels, self.sidebar_toggle):
            widget.setProperty("railCollapsed", collapsed)
            widget.style().unpolish(widget)
            widget.style().polish(widget)
        self._sidebar_layout.setAlignment(
            self.sidebar_toggle,
            Qt.AlignmentFlag.AlignHCenter if collapsed else Qt.AlignmentFlag.AlignLeft,
        )

        from system_sl.frontend.gui.motion import motion_enabled

        if collapsed:
            collapsed_width = RAIL_COLLAPSED_WIDTH
            # Symmetric insets keep the icon buttons clear of the rail card's
            # 14px rounded corners; 52 - 2*6 = 40px fits the 36px toggle and
            # matches an icon-only nav button's natural width, so the icons
            # end up centred in the rail.
            self._sidebar_layout.setContentsMargins(
                SIDEBAR_RAIL_RIGHT_MARGIN,
                SIDEBAR_VERTICAL_MARGIN,
                SIDEBAR_RAIL_RIGHT_MARGIN,
                SIDEBAR_VERTICAL_MARGIN,
            )
            self._main_layout.setStretch(0, 0)
            self._main_layout.setStretch(1, 1)

            def _finish() -> None:
                self._sidebar.setFixedWidth(collapsed_width)

            if animate and self.isVisible() and motion_enabled(self.settings):
                start = self._sidebar.width()
                self._sidebar.setMinimumWidth(start)
                self._sidebar.setMaximumWidth(start)
                animate_width(self._sidebar, collapsed_width, _finish)
            else:
                _finish()
        else:
            self._sidebar_layout.setContentsMargins(
                16, SIDEBAR_VERTICAL_MARGIN, 12, SIDEBAR_VERTICAL_MARGIN
            )
            self._main_layout.setStretch(0, 1)
            self._main_layout.setStretch(1, 3)

            def _finish() -> None:
                self._sidebar.setMinimumWidth(0)
                self._sidebar.setMaximumWidth(RAIL_EXPANDED_WIDTH)

            if animate and self.isVisible() and motion_enabled(self.settings):
                expanded_width = max(RAIL_EXPANDED_WIDTH, self._sidebar.width())
                self._sidebar.setMinimumWidth(self._sidebar.width())
                self._sidebar.setMaximumWidth(expanded_width)
                animate_width(self._sidebar, expanded_width, _finish)
            else:
                _finish()

        action = "Expand" if collapsed else "Collapse"
        self.sidebar_toggle.setIcon(
            get_icon("sidebar_expand" if collapsed else "sidebar_collapse")
        )
        self.sidebar_toggle.setToolTip(f"{action} sidebar (Ctrl+Shift+S)")
        self.sidebar_toggle.setAccessibleName(f"{action} sidebar")

    def _update_profile_hint(self) -> None:
        self.profile_hint.setVisible(
            self._goals_missing and not self._effective_sidebar_collapsed()
        )

    def _set_sidebar_button_label(self, button: QPushButton, label: str) -> None:
        """Record a button's label; the collapsed rail shows it as a tooltip."""
        self._sidebar_labels[button] = label
        collapsed = self._effective_sidebar_collapsed()
        button.setText("" if collapsed else label)
        button.setToolTip(label if collapsed else "")

    def _tray_pixmap(self, tokens: dict) -> QPixmap:
        """Load the app icon for the tray, falling back to a Qt-drawn mark.

        The PNG is bundled, so frozen builds do not need Qt's SVG plugin. The
        drawn fallback keeps the tray usable if the asset is ever missing.
        """
        icon_pixmap = QPixmap(str(get_asset_path("system-sl.png")))
        if not icon_pixmap.isNull():
            return icon_pixmap.scaled(
                64,
                64,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        pixmap = QPixmap(64, 64)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        background = QColor(tokens.get("sys_color_surface_raised", "#1a1f28"))
        accent = QColor(tokens.get("sys_color_primary", "#5b9bf8"))
        painter.setBrush(background)
        painter.setPen(accent)
        painter.drawEllipse(3, 3, 58, 58)
        painter.setPen(accent)
        painter.setFont(QFont("Arial", 19, QFont.Weight.Bold))
        painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, "SL")
        painter.end()
        return pixmap

    def _refresh_theme_target(self, target, tokens: dict) -> None:
        """Apply page-local theme styles, repolish and repaint, without aborting.

        A widget-specific failure used to stop the whole page loop, leaving
        later pages (notably Tasks) with the previous theme's inline QSS even
        though the app-wide stylesheet had already changed.
        """
        if target is None:
            return
        try:
            if hasattr(target, "refresh_theme"):
                target.refresh_theme(tokens)
            if isinstance(target, QWidget):
                style = target.style()
                if style is not None:
                    for widget in (target, *target.findChildren(QWidget)):
                        if widget.styleSheet():
                            style.unpolish(widget)
                            style.polish(widget)
                        widget.update()
                else:
                    target.update()
        except Exception:
            logger.exception("Could not refresh theme for %s", type(target).__name__)

    def _on_theme_changed(self, tokens: dict) -> None:
        """Recolour the backdrop, tray and every open tab page on palette change."""
        self._refresh_theme_target(self.centralWidget(), tokens)
        if self.tray_icon is not None:
            try:
                self.tray_icon.setIcon(QIcon(self._tray_pixmap(tokens)))
            except Exception:
                logger.exception("Could not refresh the tray icon")
        self._refresh_theme_target(getattr(self, "_corner_overlay", None), tokens)
        self._refresh_theme_target(self.notifier_view, tokens)
        pages = getattr(self, "tab_workspace", None)
        if pages is not None:
            for page in pages.all_pages():
                self._refresh_theme_target(page, tokens)
        self._refresh_theme_target(getattr(self, "agent_dock_panel", None), tokens)
        self.update()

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

    def _toggle_restore_tabs(self, enabled: bool) -> None:
        self.settings.setValue(RESTORE_TABS_KEY, enabled)
        self.settings.sync()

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
        if getattr(self, "knowledge_scheduler", None) is not None:
            self.knowledge_scheduler.stop()
        try:
            from system_sl.services.local_model_service import get_local_model_service

            get_local_model_service().stop_managed()
        except Exception:
            pass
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
                10000,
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
        self.theme_manager.shutdown()
        self._data_issue_monitor.stop()
        if self._reminders_dialog is not None:
            self._reminders_dialog.close()
        # Every tab is shut down (and the layout saved) by the workspace.
        self.tab_workspace.shutdown_all()
        dock_panel = getattr(self, "agent_dock_panel", None)
        if dock_panel is not None:
            dock_panel.shutdown()
        self.hide()
        self._stop_notifier()
        if self._update_download_thread is not None:
            self._update_download_thread.cancel()
            self._update_download_thread.wait(1500)
        if self._update_check_thread is not None:
            self._update_check_thread.wait(500)
        if self._update_progress_card is not None:
            self._update_progress_card.dismiss()
            self._update_progress_card = None
        self._sync_cancel.set()
        if self._searxng_action_worker is not None:
            self._searxng_action_worker.cancel()
        get_background_task_manager().cancel_all()
        shutdown_workers()
        from system_sl.chatbot.memory import close_checkpointer

        if all(panel.worker_stopped() for panel in self._all_chat_panels()):
            close_checkpointer()

    def open_tasks_window(self):
        self.tab_workspace.open_or_focus(TASKS)
        self.raise_()
        self.activateWindow()

    def open_goals_window(self):
        """Focus (or open) the atomic Goals Manager tab."""
        self.tab_workspace.open_or_focus(GOALS)
        self.raise_()
        self.activateWindow()

    def _on_goals_changed(self) -> None:
        from system_sl.core.goals import load_goals

        self._goals_missing = not load_goals()
        self._goals_checked = True
        self._update_profile_hint()
        goals_page = self.tab_workspace.get_page(GOALS)
        if goals_page is not None and hasattr(goals_page, "refresh_goals"):
            goals_page.refresh_goals()
        tasks_page = self.tab_workspace.get_page(TASKS)
        if tasks_page is not None and hasattr(tasks_page, "_refresh_list"):
            tasks_page._refresh_list()

    def check_startup_reminders(self, *, today=None):
        """Check STALLED / EMPTY goal reminders off the GUI thread."""
        if self._shutting_down:
            return None

        def _fetch():
            from system_sl.core.goals import get_due_reminders, load_goals

            missing = not load_goals()
            reminders = get_due_reminders(today=today, mark_reminded=True)
            return missing, reminders

        run_in_background(
            _fetch,
            on_result=self._on_startup_reminders_ready,
        )
        return None

    def _on_startup_reminders_ready(self, payload) -> None:
        if self._shutting_down or not payload:
            return
        missing, reminders = payload
        if not self._goals_checked:
            self._goals_missing = bool(missing)
            self._goals_checked = True
            self._update_profile_hint()
        if not reminders:
            return
        count = len(reminders)
        first_goal, first_status = reminders[0]
        summary = f"{first_goal.text}: {first_status.message}"
        if count > 1:
            summary += f" (+{count - 1} more)"
        show_center_toast(
            self,
            summary,
            level="warning",
            title=f"{count} goal{'s' if count != 1 else ''} needing attention",
            duration_ms=9000,
            action_text="Manage Goals",
            on_action=self.open_goals_window,
        )

    def open_intel_window(self):
        """Focus (or open) the Daily Intel tab."""
        self.tab_workspace.open_or_focus(INTEL)
        self.raise_()
        self.activateWindow()

    def open_activity_window(self):
        """Focus (or open) the Activity tab."""
        self.tab_workspace.open_or_focus(ACTIVITY)
        self.raise_()
        self.activateWindow()

    def _on_activity_tracking_changed(self, enabled: bool) -> None:
        """Keep the Settings checkbox in step after a history deletion."""
        if not enabled:
            self.activitywatch_check.blockSignals(True)
            self.activitywatch_check.setChecked(False)
            self.activitywatch_check.blockSignals(False)
            return
        run_in_background(
            lambda: bool(aw_support_status().supported),
            on_result=lambda supported: self._set_activity_checkbox_silent(bool(enabled and supported)),
        )

    def _set_activity_checkbox_silent(self, checked: bool) -> None:
        self.activitywatch_check.blockSignals(True)
        self.activitywatch_check.setChecked(checked)
        self.activitywatch_check.blockSignals(False)

    def _on_intel_briefing_ready(self, briefing):
        if self.intel_window is not None:
            self.intel_window.handle_background_briefing(briefing)

    def _start_notifier(self, notify_now: bool = True):
        """Run the hourly task reminder inside this process."""
        if self.notifier_controller is not None:
            return
        self.notifier_view = SystemNotification(host=self)
        self.notifier_controller = BackgroundServiceController(self.notifier_view)
        self.notifier_controller.task_completed.connect(
            self._on_notification_task_completed
        )
        if notify_now:
            self.notifier_controller.poll_and_render_task()

    def _on_notification_task_completed(
        self, _task_key: str = "", _title: str = ""
    ) -> None:
        """Keep the Tasks tab in step after completing a task from a reminder."""
        tasks_page = self.tab_workspace.get_page(TASKS)
        if tasks_page is not None and hasattr(tasks_page, "_refresh_list"):
            tasks_page._refresh_list()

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

    def _sync_aw_mode_controls(self) -> None:
        """Reflect the provider's current mode/URL in the AW settings controls."""
        if not hasattr(self, "aw_mode_combo"):
            return
        provider = get_provider()
        self.aw_mode_combo.blockSignals(True)
        idx = self.aw_mode_combo.findData(provider.mode)
        if idx >= 0:
            self.aw_mode_combo.setCurrentIndex(idx)
        self.aw_mode_combo.blockSignals(False)
        if hasattr(self, "aw_url_field"):
            self.aw_url_field.setText(
                getattr(provider, "base_url", "") or DEFAULT_EXTERNAL_URL
            )
            external = provider.mode == MODE_EXTERNAL
            self.aw_url_field.setVisible(external)
            if hasattr(self, "aw_url_row"):
                self.aw_url_row.setVisible(external)

    def _on_aw_mode_changed(self, _index: int) -> None:
        mode = self.aw_mode_combo.currentData()
        enabled = self.activitywatch_check.isChecked()
        if mode == MODE_OFF:
            provider = get_provider()
            if provider.mode == MODE_MANAGED:
                provider.disable()
            set_aw_mode(MODE_OFF, enabled=False)
            self.activitywatch_check.blockSignals(True)
            self.activitywatch_check.setChecked(False)
            self.activitywatch_check.blockSignals(False)
            self._sync_aw_mode_controls()
            return
        if mode == MODE_EXTERNAL:
            url = self.aw_url_field.text().strip().rstrip("/")
            if not url.startswith(("http://", "https://")):
                show_toast(
                    self,
                    "Enter an http:// or https:// address.",
                    level="warning",
                    title="Invalid address",
                )
                self._sync_aw_mode_controls()
                return
            set_aw_mode(MODE_EXTERNAL, url, enabled=enabled)
            if enabled:
                self._toggle_activitywatch(True)
            self._sync_aw_mode_controls()
            return
        set_aw_mode(MODE_MANAGED, enabled=enabled)
        if enabled:
            self._toggle_activitywatch(True)
        self._sync_aw_mode_controls()

    def _on_aw_url_edited(self) -> None:
        if not hasattr(self, "aw_mode_combo"):
            return
        if self.aw_mode_combo.currentData() != MODE_EXTERNAL:
            return
        url = _clean_aw_url(self.aw_url_field.text())
        if url is None:
            QMessageBox.warning(
                self,
                "Invalid address",
                "Enter an http:// or https:// address.",
            )
            self._sync_aw_mode_controls()
            return
        provider = get_provider()
        if (
            provider.mode == MODE_EXTERNAL
            and url == (getattr(provider, "base_url", "") or "").rstrip("/")
        ):
            return
        set_aw_mode(
            MODE_EXTERNAL, url, enabled=self.activitywatch_check.isChecked()
        )
        if not probe_server(url, timeout=2.0):
            QMessageBox.information(
                self,
                "ActivityWatch server not responding",
                f"No server answered at {url} yet.\n\n"
                "Tracking will use it automatically once it is running.",
            )
        self._sync_aw_mode_controls()

    def _toggle_activitywatch(self, enabled: bool) -> None:
        self.activitywatch_check.setEnabled(False)

        def _apply() -> dict:
            if not enabled:
                get_provider().disable()
                return {"action": "disabled"}
            support = aw_support_status()
            if not support.supported:
                return {"action": "unsupported", "reason": support.reason}
            provider = get_provider()
            if provider.mode == MODE_EXTERNAL:
                provider.enable()
                alive = provider.is_server_alive()
                return {"action": "external", "alive": alive, "url": provider.base_url}
            if not aw_binaries.ensure_binaries():
                detection = detect_aw()
                if detection.server_running and detection.server_url:
                    set_aw_mode(MODE_EXTERNAL, detection.server_url, enabled=True)
                    return {"action": "detected_external", "url": detection.server_url}
                return {"action": "needs_install"}
            ext_status = provider.enable()
            return {"action": "enabled", "ext_status": ext_status}

        def _done(outcome: dict) -> None:
            self.activitywatch_check.setEnabled(True)
            action = outcome.get("action")
            if action == "unsupported":
                self.activitywatch_check.blockSignals(True)
                self.activitywatch_check.setChecked(False)
                self.activitywatch_check.blockSignals(False)
                show_toast(
                    self,
                    f"{outcome.get('reason', '')} Tracking stays disabled on this machine.",
                    level="warning",
                    title="ActivityWatch Unavailable",
                )
            elif action == "external" and not outcome.get("alive"):
                show_toast(
                    self,
                    f"No server answered at {outcome.get('url')} yet. "
                    "Tracking will use it automatically once running.",
                    level="info",
                    title="ActivityWatch server not responding",
                )
            elif action == "detected_external":
                self._sync_aw_mode_controls()
                show_toast(
                    self,
                    f"Connected to existing ActivityWatch at {outcome.get('url')}.",
                    level="success",
                    title="ActivityWatch",
                )
            elif action == "needs_install":
                self.activitywatch_check.blockSignals(True)
                self.activitywatch_check.setChecked(False)
                self.activitywatch_check.blockSignals(False)
                self._maybe_offer_aw_install(force=True)
            elif action == "enabled" and outcome.get("ext_status") == "needs_relogin":
                show_toast(
                    self,
                    "GNOME Wayland extension installed. Log out and back in once to activate window tracking.",
                    level="info",
                    title="ActivityWatch setup",
                    duration_ms=8000,
                )

        def _fail(err: str) -> None:
            self.activitywatch_check.setEnabled(True)
            show_toast(self, err, level="error", title="ActivityWatch")

        run_in_background(_apply, on_result=_done, on_error=_fail)

    def _maybe_offer_aw_install(self, force: bool = False) -> None:
        """Offer the managed ActivityWatch install when nothing was found.

        Shown once on first run (or forced from the tracking checkbox when
        enabling finds no binaries). Any explicit answer dismisses it for
        good; a failed download may be retried from the checkbox.
        """
        if get_background_task_manager().is_running("aw-install"):
            return
        if not force and not should_offer_install(
            supported=aw_support_status().supported
        ):
            return
        manifest = aw_binaries.load_manifest()
        version = aw_binaries.manifest_version(manifest) or "the pinned release"
        box = QMessageBox(self)
        box.setWindowTitle("Install ActivityWatch?")
        box.setIcon(QMessageBox.Question)
        box.setText(
            "THE SYSTEM can track which apps and windows you use (and when "
            "you are away) entirely on this machine, giving your goals and "
            "briefings real context.\n\n"
            "ActivityWatch is not installed yet. Install the managed copy "
            f"(version {version}, one-time download) now?"
        )
        install_btn = box.addButton("Install now", QMessageBox.AcceptRole)
        own_btn = box.addButton("Use my own server...", QMessageBox.ActionRole)
        later_btn = box.addButton("Not now", QMessageBox.RejectRole)
        box.setDefaultButton(later_btn)
        box.exec()
        clicked = box.clickedButton()
        if clicked is install_btn:
            self._start_aw_install()
        elif clicked is own_btn:
            self._prompt_external_aw_server()
        else:
            mark_install_prompt_dismissed()
            set_aw_mode(MODE_MANAGED, enabled=False)
            self.activitywatch_check.blockSignals(True)
            self.activitywatch_check.setChecked(False)
            self.activitywatch_check.blockSignals(False)

    def _prompt_external_aw_server(self) -> None:
        detected = detect_aw()
        initial_url = detected.server_url or DEFAULT_EXTERNAL_URL
        url, ok = QInputDialog.getText(
            self,
            "Your ActivityWatch server",
            "Server address:",
            text=initial_url,
        )
        url = _clean_aw_url(url) if ok else None
        if url is None:
            if ok:
                QMessageBox.warning(
                    self,
                    "Invalid address",
                    "Enter an http:// or https:// address.",
                )
            mark_install_prompt_dismissed()
            set_aw_mode(MODE_MANAGED, enabled=False)
            return
        set_aw_mode(MODE_EXTERNAL, url, enabled=True)
        mark_install_prompt_dismissed()
        self.activitywatch_check.blockSignals(True)
        self.activitywatch_check.setChecked(True)
        self.activitywatch_check.blockSignals(False)
        self._sync_aw_mode_controls()
        run_in_background(
            lambda: probe_server(url, timeout=2.0),
            on_result=lambda alive: (
                None
                if alive
                else show_toast(
                    self,
                    f"No server answered at {url} yet. Tracking will use it once running.",
                    level="info",
                    title="ActivityWatch server not responding",
                )
            ),
        )

    def _start_aw_install(self) -> None:
        manager = get_background_task_manager()
        if manager.is_running("aw-install"):
            show_toast(self, "ActivityWatch is already downloading.", level="info", title="ActivityWatch")
            return

        def _job(ctx):
            result = install_aw(
                progress_cb=lambda done, total: ctx.report_bytes(
                    done, total, prefix="Downloading "
                ),
                cancel_event=ctx.cancel_event,
            )
            ctx.report_status("Enabling ActivityWatch…")
            mark_install_prompt_dismissed()
            set_aw_mode(MODE_MANAGED, enabled=True)
            ext_status = enable_activitywatch()
            return {"result": result, "ext_status": ext_status}

        manager.start_job(
            "aw-install",
            "Installing ActivityWatch",
            _job,
            kind="install",
            status_text="Downloading ActivityWatch…",
            cancellable=True,
            on_done=self._on_aw_install_finished,
            on_error=self._on_aw_install_failed,
        )

    def _on_aw_install_finished(self, payload: dict) -> None:
        result = payload.get("result") if isinstance(payload, dict) and "result" in payload else payload
        ext_status = payload.get("ext_status") if isinstance(payload, dict) else None
        self.activitywatch_check.blockSignals(True)
        self.activitywatch_check.setChecked(True)
        self.activitywatch_check.blockSignals(False)
        self._sync_aw_mode_controls()
        if ext_status == "needs_relogin":
            show_toast(
                self,
                "GNOME Wayland extension installed. Log out and back in once to activate window tracking.",
                level="info",
                title="ActivityWatch installed",
                duration_ms=8000,
            )
        else:
            version = (result or {}).get("version") or ""
            suffix = f" ({version})" if version else ""
            show_toast(
                self,
                f"ActivityWatch{suffix} is installed and tracking is on.",
                level="success",
                title="ActivityWatch installed",
            )

    def _on_aw_install_failed(self, message: str, cancelled: bool = False) -> None:
        if cancelled:
            show_toast(
                self,
                "ActivityWatch download cancelled.",
                level="info",
                title="ActivityWatch",
            )
            return
        show_toast(
            self,
            f"{message} Retry anytime from Settings → ActivityWatch.",
            level="error",
            title="ActivityWatch install failed",
        )

    def _start_model_warmup(self) -> None:
        manager = get_background_task_manager()
        if manager.is_running("model-warmup"):
            return

        def _job(ctx):
            from system_sl.core.vector_converter import get_shared_model

            def _progress(done: int, total: int | None) -> None:
                ctx.report_bytes(done, total, prefix="Downloading model… ")

            get_shared_model(progress_cb=_progress)
            return True

        # Stay hidden when the model is already cached locally; only appear in
        # the corner progress stack if an actual download starts.
        manager.start_job(
            "model-warmup",
            "First-time setup: embedding model",
            _job,
            kind="warmup",
            status_text="Downloading embedding model…",
            cancellable=False,
            hidden=True,
            on_error=self._on_model_warmup_failed,
        )

    def _on_model_warmup_failed(self, message: str, _cancelled: bool = False) -> None:
        show_toast(
            self,
            f"{message} Goal matching needs a one-time ~91 MB download; restart when online to retry.",
            level="warning",
            title="Embedding model download failed",
            duration_ms=9000,
        )

    def _on_break_threshold_changed(self, *_args) -> None:
        """Persist the break threshold and rebuild derived sessions in the background."""
        minutes = self.break_combo.currentData()
        if not isinstance(minutes, int) or minutes == configured_break_minutes():
            return

        def _rebuild() -> None:
            set_break_minutes(minutes)
            from system_sl.services import activity_store

            activity_store.invalidate_index()

        def _done(_res=None) -> None:
            if self.activity_window is not None:
                self.activity_window.refresh()

        run_in_background(
            _rebuild,
            on_result=_done,
            on_error=lambda err: logger.warning("could not rebuild activity sessions: %s", err),
        )

    def sync_google_tasks(self):
        if self._sync_thread is not None:
            self._sync_cancel.set()
            self.google_button.setEnabled(False)
            self._set_sidebar_button_label(self.google_button, "Cancelling...")
            return
        self._set_sidebar_button_label(self.google_button, "Syncing... (cancel)")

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
        self.notify(text, duration_ms=3000)

    def _on_google_sync_failed(self, error: str):
        if self._sync_cancel.is_set():
            return
        show_toast(self, error, level="warning", title="Google Sync Failed")

    def _cleanup_google_sync(self):
        self.google_button.setEnabled(True)
        self._set_sidebar_button_label(self.google_button, "Google")
        self._sync_worker = None
        self._sync_thread = None

    def install_desktop_shortcut(self):
        """Move the AppImage to ~/Applications and add a menu entry in the background."""
        manager = get_background_task_manager()
        if manager.is_running("desktop-install"):
            show_toast(self, "Desktop installation is already running.", level="info")
            return
        appimage_path = os.environ.get("APPIMAGE", "")

        def _done(result: int) -> None:
            if result == 0:
                show_toast(
                    self,
                    f"Installed at {appimage_path} and added to your applications menu.",
                    level="success",
                    title="Installed",
                )
            else:
                show_toast(
                    self,
                    "Could not install the app. Make sure you're running from the AppImage.",
                    level="warning",
                    title="Install failed",
                )

        manager.start_job(
            "desktop-install",
            "Installing app shortcut",
            lambda _ctx: install_desktop_entry(),
            kind="install",
            status_text="Copying AppImage and creating menu entry…",
            cancellable=False,
            on_done=_done,
            on_error=lambda err, _c: show_toast(self, err, level="error", title="Install failed"),
        )

    def show_about_dialog(self):
        """Show the About dialog with version information."""
        box = QMessageBox(self)
        box.setWindowTitle("About THE SYSTEM")
        box.setTextFormat(Qt.TextFormat.RichText)
        box.setText(
            f"<b>THE SYSTEM</b><br>"
            f"Version: {__version__}<br>"
            f"<br>"
            f"A Solo Leveling-inspired task management system.<br>"
            f"<br>"
            f"© 2024–2026 sproutcake23<br>"
            f"Licensed under GPL-3.0"
        )
        box.setStandardButtons(QMessageBox.StandardButton.Ok)
        logo_path = get_asset_path("system-sl-logo.png")
        logo = QPixmap(str(logo_path)) if logo_path.is_file() else QPixmap()
        if not logo.isNull():
            box.setIconPixmap(
                logo.scaledToHeight(160, Qt.TransformationMode.SmoothTransformation)
            )
        elif not self.windowIcon().isNull():
            box.setIconPixmap(self.windowIcon().pixmap(64, 64))
        box.exec()

    def _on_theme_combo_changed(self, index: int) -> None:
        if index < 0:
            return
        mode = self.theme_combo.itemData(index)
        if isinstance(mode, str) and mode != self.theme_manager.mode:
            self.theme_manager.set_mode(mode, persist=True)

    def _sync_theme_mode_controls(self, mode: str) -> None:
        """Keep the sidebar quick-cycle button and Settings combo in sync."""
        if hasattr(self, "theme_combo"):
            index = self.theme_combo.findData(mode)
            if index >= 0 and self.theme_combo.currentIndex() != index:
                self.theme_combo.blockSignals(True)
                self.theme_combo.setCurrentIndex(index)
                self.theme_combo.blockSignals(False)
        if hasattr(self, "theme_quick_btn"):
            label = THEME_MODE_LABELS.get(mode, mode)
            self.theme_quick_btn.setToolTip(
                f"Theme: {label} — click to cycle to the next mode"
            )

    def _toggle_reduce_motion(self, enabled: bool) -> None:
        self.settings.setValue("reduce_motion", bool(enabled))
        self.settings.sync()

    def _update_transparency_label(self, percent: int) -> None:
        label = getattr(self, "transparency_value_label", None)
        if label is not None:
            label.setText(f"{clamp_transparency(percent)}%")

    def _on_transparency_changed(self, value: int) -> None:
        percent = clamp_transparency(value)
        self.settings.setValue(WINDOW_TRANSPARENCY_KEY, percent)
        self.settings.sync()
        self._update_transparency_label(percent)
        apply_window_transparency(self, percent)

    def notify(self, message: str, duration_ms: int = 2200) -> None:
        """Show a lightweight non-blocking toast over the main window."""
        show_toast(self, message, duration_ms=duration_ms)

    def _cycle_theme_mode(self) -> None:
        current = self.theme_manager.mode
        order = THEME_MODES
        next_mode = order[(order.index(current) + 1) % len(order)] if current in order else order[0]
        self.theme_manager.set_mode(next_mode, persist=True)
        self._sync_theme_mode_controls(next_mode)
        self.notify(f"Theme: {THEME_MODE_LABELS.get(next_mode, next_mode)}")

    def _sync_sidebar_active(self, _index: int = -1) -> None:
        """Highlight the sidebar pill matching the active feature tab."""
        record = self.tab_workspace._record_at(self.tab_workspace.tabs.currentIndex())
        kind = record.kind if record is not None else None
        mapping = {
            TASKS: self.task_button,
            INTEL: self.intel_button,
            ACTIVITY: self.activity_button,
            GOALS: self.goals_button,
            SETTINGS: self.settings_button,
        }
        for tab_kind, button in mapping.items():
            button.setChecked(kind == tab_kind)

    def _toggle_auto_update(self):
        enabled = self.auto_update_check.isChecked()
        save_auto_update_preference(enabled)

    def _set_update_controls_busy(self, busy: bool, label: str = "Check for Updates"):
        button = getattr(self, "check_updates_btn", None)
        if button is None:
            return
        button.setEnabled(not busy)
        button.setText(tr(label) if busy else tr("Check for Updates"))

    def _check_for_updates(self):
        """Automatic startup check: silent, throttled, installs when enabled."""
        if not load_auto_update_preference():
            return
        if self._update_check_thread is not None or self._update_download_thread is not None:
            return
        thread = UpdateCheckThread(force=False, parent=self)
        self._update_check_thread = thread
        self.update_thread = thread
        thread.update_found.connect(self._start_update_download)
        thread.finished.connect(self._on_update_check_finished)
        thread.start()

    def _manual_check_for_updates(self):
        """User-clicked check: bypass throttle and report the outcome."""
        if self._update_check_thread is not None or self._update_download_thread is not None:
            return
        self._set_update_controls_busy(True, "Checking…")
        thread = UpdateCheckThread(force=True, parent=self)
        self._update_check_thread = thread
        self.update_thread = thread
        thread.update_found.connect(self._on_manual_update_found)
        thread.up_to_date.connect(self._on_manual_update_up_to_date)
        thread.check_failed.connect(self._on_manual_update_check_failed)
        thread.finished.connect(self._on_update_check_finished)
        thread.start()

    def _on_update_check_finished(self):
        thread = self._update_check_thread
        self._update_check_thread = None
        if thread is not None:
            thread.deleteLater()
        if self.update_thread is thread:
            self.update_thread = None
        downloading = self._update_download_thread is not None
        self._set_update_controls_busy(
            downloading, "Updating…" if downloading else "Check for Updates"
        )

    def _on_manual_update_found(self, release):
        if not isinstance(release, dict):
            return
        latest = str(release.get("tag_name", "")).lstrip("v")
        url = str(release.get("html_url", "") or "")
        current = get_current_version()
        box = QMessageBox(self)
        box.setWindowTitle("Update Available")
        box.setIcon(QMessageBox.Icon.Information)
        box.setText(
            f"Version {latest} is available (you have v{current}).\n\nUpdate now?"
        )
        if url:
            box.setInformativeText(f"Release notes: {url}")
        update_btn = box.addButton("Update Now", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("Later", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(update_btn)
        box.exec()
        if box.clickedButton() is update_btn:
            self._start_update_download(release)

    def _on_manual_update_up_to_date(self, version):
        current = str(version or get_current_version()).lstrip("v")
        show_toast(
            self,
            f"You're on the latest version (v{current}).",
            level="success",
            title="Up to date",
            duration_ms=4000,
        )

    def _on_manual_update_check_failed(self, message):
        show_toast(
            self,
            message,
            level="warning",
            title="Update check failed",
            duration_ms=8000,
        )

    def _start_update_download(self, release):
        if not isinstance(release, dict):
            return
        if self._update_download_thread is not None:
            return
        self._set_update_controls_busy(True, "Updating…")
        self._update_progress_card = show_progress_toast(
            self, "Updating THE SYSTEM", "Preparing update…"
        )
        thread = UpdateDownloadThread(release, parent=self)
        self._update_download_thread = thread
        thread.stage.connect(self._on_update_stage)
        thread.bytes_progress.connect(self._on_update_bytes_progress)
        thread.update_complete.connect(self._on_update_complete)
        thread.finished.connect(self._on_update_download_finished)
        thread.start()

    def _on_update_stage(self, text):
        card = self._update_progress_card
        if card is not None:
            card.set_status(text, indeterminate=not str(text).startswith("Downloading"))

    def _on_update_bytes_progress(self, done, total):
        card = self._update_progress_card
        if card is not None:
            card.set_bytes(done, total)

    def _on_update_complete(self, success, message):
        card = self._update_progress_card
        if card is not None:
            card.dismiss()
            self._update_progress_card = None
        level = "success" if success else "warning"
        title = "Update" if success else "Update failed"
        show_toast(
            self,
            message,
            level=level,
            title=title,
            duration_ms=7000 if success else 8000,
        )

    def _on_update_download_finished(self):
        thread = self._update_download_thread
        self._update_download_thread = None
        if thread is not None:
            thread.deleteLater()
        self._set_update_controls_busy(False)


def _finish_check(flag, ok, details):
    report = sys.argv[sys.argv.index(flag) + 1:]
    if report:
        with open(report[0], "w", encoding="utf-8") as report_file:
            report_file.write(details + "\n")
    print(details)
    sys.stdout and sys.stdout.flush()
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
    model and onnxruntime made it into the bundle, and that the retired spaCy
    backend did not.
    """
    problems = []
    description = "embedding model"
    try:
        from system_sl.core.vector_converter import (
            SENTENCE_TRANSFORMER_MODEL,
            _setup_instance,
        )

        description = SENTENCE_TRANSFORMER_MODEL
        # The model is not bundled; the embedder resolves the pinned files
        # from the HuggingFace cache (downloading once on first use). This
        # gate proves the bundled onnxruntime/tokenizers actually load.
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
def _run_web_search_check():
    """Verify the frozen build carries ddgs and its native primp backend."""
    problems = []
    try:
        from ddgs import DDGS
        import primp

        from system_sl.chatbot.web_search import run_web_search
        from system_sl.services import searxng as searxng_service

        if not callable(getattr(DDGS, "text", None)):
            problems.append("ddgs has no text search")
        if not hasattr(primp, "Client"):
            problems.append("primp native backend is unavailable")
        if not callable(run_web_search):
            problems.append("web search tool helper is missing")
        if not callable(getattr(searxng_service, "install_searxng", None)):
            problems.append("SearXNG installer helper is missing")
        for template in ("docker-compose.yml", "settings.yml"):
            try:
                searxng_service.template_text(template)
            except Exception as exc:
                problems.append(f"SearXNG template {template} is missing: {exc}")
    except Exception as e:
        problems.append(f"{type(e).__name__}: {e}")

    ok = not problems
    details = (
        "Web search check failed: " + "; ".join(problems)
        if problems
        else "Web search check passed"
    )
    _finish_check("--check-web-search", ok, details)


def _run_research_check():
    """Verify B2 packaging: manifest present, crawler stack NOT bundled.

    The Deep Research worker is a separate downloadable binary, so in a
    frozen main build crawl4ai/playwright/spider_rs/litellm must be absent — their
    presence would mean the payload leaked into the app artifact. In a
    source checkout their presence is normal (the research extra), so the
    absence assertion only applies when frozen.
    """
    problems = []
    details = ""
    try:
        import importlib.util

        from system_sl.research.browser_detect import detect_system_browser
        from system_sl.services.research_installer import load_manifest, worker_status

        manifest = load_manifest()
        if not str(manifest.get("worker_version") or ""):
            problems.append("research manifest pins no worker version")
        status = worker_status()
        browser_label = detect_system_browser().label
        if getattr(sys, "frozen", False):
            for module_name in ("crawl4ai", "playwright", "patchright", "spider_rs", "litellm"):
                if importlib.util.find_spec(module_name) is not None:
                    problems.append(f"{module_name} must not be bundled in the main app (B2)")
        configured_note = (
            "worker download configured"
            if status["configured"]
            else "worker download not configured yet (placeholder manifest)"
        )
        details = (
            f"worker {manifest.get('worker_version') or '?'}; {configured_note}; "
            f"installed={status['installed']}; browser: {browser_label}"
        )
    except Exception as e:
        problems.append(f"{type(e).__name__}: {e}")

    ok = not problems
    details = (("Research check failed: " + "; ".join(problems) + (f" ({details})" if details else "")) if problems else f"Research check passed ({details})")
    _finish_check("--check-research", ok, details)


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
        if window.windowIcon().isNull():
            problems.append("window icon is missing")

        # Fast visual smoke: every primary v1 view must render non-blank pixels.
        for kind in (ACTIVITY, TASKS, INTEL, GOALS):
            window.tab_workspace.open_or_focus(kind)
            app.processEvents()
            image = window.grab().toImage()
            samples = {
                image.pixelColor(x, y).name()
                for y in range(0, image.height(), 19)
                for x in range(0, image.width(), 19)
            }
            if len(samples) < 6:
                problems.append(f"blank or flat render on {kind} view ({len(samples)} colours)")

        sounds = list_available_sounds()
        if not sounds:
            problems.append("no bundled sounds")
        else:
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

    # Optional start-up timings: ``--profile-startup`` prints the cost of each
    # stage so a regression is visible without a profiler. ``_mark`` is a
    # no-op otherwise.
    _profile_start = None
    if "--profile-startup" in sys.argv:
        import os as _os
        import time as _time

        _profile_start = float(_os.environ.get("SYSTEM_SL_STARTUP_T0") or 0) or None
        _last = _time.perf_counter()

        def _mark(label: str) -> None:
            nonlocal _last
            now = _time.perf_counter()
            total = f", total {(now - _profile_start) * 1000:.0f} ms" if _profile_start else ""
            print(f"[startup] {label}: {(now - _last) * 1000:.0f} ms{total}", flush=True)
            _last = now
    else:
        def _mark(label: str) -> None:
            pass

    if _profile_start is not None:
        _mark("import gui.main")

    if "--check-activitywatch" in sys.argv:
        configure_logging()
        from system_sl.services.aw_check import main as check_main

        return check_main(sys.argv)

    if "--aw-bg" in sys.argv:
        # aw_bg_main chooses its own log path, so do not configure here.
        from system_sl.frontend.gui.aw_bg_main import main as aw_bg_main

        return aw_bg_main()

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
    if "--check-web-search" in sys.argv:
        _run_web_search_check()
    if "--check-research" in sys.argv:
        _run_research_check()
    if "--bg" in sys.argv:
        from system_sl.frontend.gui.notifier import main as notifier_main
        return notifier_main()

    # Handle --install-desktop flag before Qt initialization
    if "--install-desktop" in sys.argv:
        return install_desktop_entry()

    # Swap in a staged AppImage replacement before anything else touches disk.
    apply_pending_update()

    # Stop old copies left over from a previous version and restart the
    # background helpers on the new image before the window opens.
    try:
        from system_sl.utils.process_cleanup import reap_stale_app_processes

        reap_stale_app_processes()
    except Exception:
        logging.getLogger(__name__).debug(
            "Could not reap stale app processes", exc_info=True
        )

    app = QApplication(sys.argv)
    app_icon = get_asset_path("system-sl.png")
    if app_icon.is_file():
        app.setWindowIcon(QIcon(str(app_icon)))
    _mark("QApplication")

    # Register bundled fonts: Geist and JetBrains Mono
    from PySide6.QtGui import QFontDatabase
    from pathlib import Path
    fonts_dir = Path(__file__).parent / "assets" / "fonts"
    for font_file in fonts_dir.glob("*.ttf"):
        QFontDatabase.addApplicationFont(str(font_file))
    _mark("fonts")

    initialize_icons()
    get_theme_manager(app).start()
    app.setQuitOnLastWindowClosed(False)
    _mark("icons + theme")

    try:
        main_window = MainWindow()
        _mark("MainWindow()")
        main_window.show()
        _mark("first show()")
        main_window._start_model_warmup()
        main_window._check_for_updates()

        def _startup_background_init() -> dict:
            initialize_application_autostart()
            gnome_ext_status = "not_needed"
            offer_install = False
            try:
                _aw_provider = get_provider()
                if (
                    _aw_provider.mode == MODE_MANAGED
                    and _aw_provider.is_enabled()
                    and aw_binaries.ensure_binaries()
                ):
                    gnome_ext_status = _aw_provider.enable()
            except Exception:
                logging.getLogger(__name__).warning(
                    "Could not enable ActivityWatch at startup", exc_info=True
                )
            try:
                offer_install = should_offer_install(
                    supported=aw_support_status().supported
                )
            except Exception:
                logging.getLogger(__name__).debug(
                    "could not check ActivityWatch install offer", exc_info=True
                )
            return {
                "gnome_ext_status": gnome_ext_status,
                "offer_install": offer_install,
            }

        def _after_startup_init(outcome: dict) -> None:
            if getattr(main_window, "_shutting_down", False):
                return
            if outcome.get("offer_install"):
                QTimer.singleShot(800, main_window._maybe_offer_aw_install)
            if outcome.get("gnome_ext_status") == "needs_relogin":
                show_toast(
                    main_window,
                    "ActivityWatch installed the GNOME Wayland extension. "
                    "Log out and back in once to activate window tracking.",
                    level="info",
                    title="GNOME Wayland Window Tracking",
                    duration_ms=9000,
                )

        run_in_background(_startup_background_init, on_result=_after_startup_init)
        QTimer.singleShot(1200, main_window.prewarm_chat_agent)
        QTimer.singleShot(1800, main_window._auto_heal_searxng)

    except Exception:
        import traceback
        traceback.print_exc()
        sys.exit(1)

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
