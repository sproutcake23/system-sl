"""Settings tab for automatic visited-link -> knowledge notes processing."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from system_sl.knowledge.config import (
    format_timestamp,
    load_knowledge_config,
    save_knowledge_config,
)
from system_sl.knowledge.pipeline import default_knowledge_dir


class KnowledgeSettingsPage(QWidget):
    """Knowledge tab: on/off, interval, limits, Run now, last-run status."""

    saved = Signal()
    run_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        intro = QLabel(
            "Automatically turn pages you visited into structured notes and an "
            "index (~/Documents/System-SL/knowledge). Runs in the background "
            "while the app is open, including in the tray."
        )
        intro.setWordWrap(True)
        root.addWidget(intro)

        box = QGroupBox("Visited-link notes")
        form = QFormLayout(box)

        self.enabled_check = QCheckBox("Process visited links automatically")
        self.enabled_check.setToolTip(
            "Off by default. When on, due runs process links since the last run."
        )
        form.addRow(self.enabled_check)

        self.interval_spin = QSpinBox()
        self.interval_spin.setRange(1, 168)
        self.interval_spin.setSuffix(" hours")
        self.interval_spin.setToolTip("How often to run (default 6 hours).")
        form.addRow("Run every:", self.interval_spin)

        self.max_links_spin = QSpinBox()
        self.max_links_spin.setRange(0, 1000)
        self.max_links_spin.setToolTip("Maximum links per run; 0 means no limit.")
        form.addRow("Max links per run (0 = unlimited):", self.max_links_spin)

        self.exploring_check = QCheckBox("Include Exploring links")
        self.exploring_check.setToolTip(
            "Also write notes for pages not aligned with goals/work/learning."
        )
        form.addRow(self.exploring_check)

        self.remote_check = QCheckBox("Allow remote LLM for notes")
        self.remote_check.setToolTip(
            "Off by default: notes use the local model (Settings → Local Model) "
            "or a plain extractive summary. On allows the configured chat LLM "
            "to receive page text."
        )
        form.addRow(self.remote_check)

        self.summarize_chats_check = QCheckBox("Summarize yesterday's chats daily")
        self.summarize_chats_check.setToolTip(
            "Once a day, write chats/YYYY-MM-DD.md into the knowledge folder "
            "summarizing that day's conversations. Uses the same local-first "
            "model rules as link notes. Turn off to disable."
        )
        form.addRow(self.summarize_chats_check)
        root.addWidget(box)

        actions = QHBoxLayout()
        self.save_button = QPushButton("Save Settings")
        self.save_button.clicked.connect(self._on_save)
        actions.addWidget(self.save_button)
        self.run_button = QPushButton("Run Now")
        self.run_button.setToolTip("Process visited links once now.")
        self.run_button.clicked.connect(self.run_requested.emit)
        actions.addWidget(self.run_button)
        self.open_folder_button = QPushButton("Open Knowledge Folder")
        self.open_folder_button.clicked.connect(self._open_folder)
        actions.addWidget(self.open_folder_button)
        self.open_index_button = QPushButton("Open Index")
        self.open_index_button.clicked.connect(self._open_index)
        actions.addWidget(self.open_index_button)
        root.addLayout(actions)

        self.folder_label = QLabel(f"Folder: {default_knowledge_dir()}")
        self.folder_label.setTextFormat(Qt.PlainText)
        self.folder_label.setWordWrap(True)
        root.addWidget(self.folder_label)

        self.status_label = QLabel("")
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)
        root.addStretch(1)

        self.reload()

    # -- persistence ---------------------------------------------------
    def reload(self) -> None:
        config = load_knowledge_config()
        self.enabled_check.setChecked(config.enabled)
        self.interval_spin.setValue(int(config.interval_hours) or 6)
        self.max_links_spin.setValue(int(config.max_links))
        self.exploring_check.setChecked(config.include_exploring)
        self.remote_check.setChecked(config.allow_remote)
        self.summarize_chats_check.setChecked(config.summarize_chats)
        self._show_last_status(config.last_status, config.last_run_at)

    def _show_last_status(self, status: dict, last_run_at) -> None:
        if not status and not last_run_at:
            self.status_label.setText("Last run: never")
            return
        parts = [f"Last run: {format_timestamp(last_run_at)}"]
        if status.get("error"):
            parts.append(f"error: {status['error']}")
        else:
            parts.append(
                "considered {c}, notes {n}, skipped {s}, failed {f}".format(
                    c=status.get("considered", 0),
                    n=status.get("notes_written", 0),
                    s=status.get("skipped", 0),
                    f=status.get("failed", 0),
                )
            )
        if status.get("chat_day"):
            parts.append(
                f"chat summary {status['chat_day']}: "
                f"{'written' if status.get('chats_written') else 'none'}"
            )
        self.status_label.setText(" · ".join(parts))

    def set_run_status(self, status: dict) -> None:
        self._show_last_status(status or {}, None)

    def set_running(self, running: bool) -> None:
        self.run_button.setEnabled(not running)
        if running:
            self.status_label.setText("Running…")

    def _build_config(self):
        config = load_knowledge_config()
        config.enabled = self.enabled_check.isChecked()
        config.interval_hours = float(self.interval_spin.value())
        config.max_links = int(self.max_links_spin.value())
        config.include_exploring = self.exploring_check.isChecked()
        config.allow_remote = self.remote_check.isChecked()
        config.summarize_chats = self.summarize_chats_check.isChecked()
        return config

    def _on_save(self) -> None:
        try:
            config = self._build_config()
            save_knowledge_config(config)
        except Exception as exc:  # noqa: BLE001 - show it, don't crash
            self.status_label.setText(f"Could not save settings: {exc}")
            return
        self.status_label.setText("Settings saved.")
        self.saved.emit()

    # -- folder helpers --------------------------------------------------
    def _open_folder(self) -> None:
        from PySide6.QtGui import QDesktopServices
        from PySide6.QtCore import QUrl

        folder = default_knowledge_dir()
        folder.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def _open_index(self) -> None:
        from PySide6.QtGui import QDesktopServices
        from PySide6.QtCore import QUrl

        index = default_knowledge_dir() / "index.md"
        if index.is_file():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(index)))
        else:
            self.status_label.setText("No index yet — run processing first.")
