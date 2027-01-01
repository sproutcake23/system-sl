"""Compact non-modal corner widget displaying active background jobs."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from system_sl.frontend.gui.theme import get_current_theme_tokens
from system_sl.services.background_tasks import (
    BackgroundJob,
    BackgroundTaskManager,
    get_background_task_manager,
)

_CARD_WIDTH = 320


class _JobCard(QFrame):
    """One compact progress card for a running install/download/sync job."""

    def __init__(
        self,
        job: BackgroundJob,
        on_cancel,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.job_id = job.id
        self.setObjectName("bgJobCard")
        self.setFixedWidth(_CARD_WIDTH)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Maximum)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(4)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(6)

        self.title_label = QLabel(job.label)
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        self.title_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum
        )
        top.addWidget(self.title_label, stretch=1)

        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setObjectName("bgJobCancel")
        self.cancel_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_button.setVisible(job.cancellable)
        self.cancel_button.clicked.connect(lambda: on_cancel(job.id))
        top.addWidget(self.cancel_button)
        root.addLayout(top)

        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(5)
        root.addWidget(self.progress)

        self.status_label = QLabel(job.status_text)
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setWordWrap(True)
        self.status_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum
        )
        root.addWidget(self.status_label)

        self.update_job(job)
        self.refresh_theme()

    def update_job(self, job: BackgroundJob) -> None:
        self.title_label.setText(job.label)
        self.status_label.setText(job.status_text)
        self.cancel_button.setVisible(job.cancellable)
        if job.status_text.lower().startswith("cancelling"):
            self.cancel_button.setEnabled(False)
        if job.total > 0:
            self.progress.setMaximum(100)
            pct = max(0, min(100, int(job.done * 100 / job.total)))
            self.progress.setValue(pct)
        else:
            self.progress.setMaximum(0)

    def refresh_theme(self, tokens: dict | None = None) -> None:
        tokens = tokens or get_current_theme_tokens()
        surface = tokens.get("sys_color_surface_raised", "#0e1626")
        border = tokens.get("sys_color_border", "#2b394f")
        primary = tokens.get("sys_color_primary", "#5b9bf8")
        text = tokens.get("sys_color_text_main", "#e6eef9")
        secondary = tokens.get("sys_color_text_secondary", "#9ab0cc")
        self.setStyleSheet(
            f"#bgJobCard {{ background: {surface}; border: 1px solid {border}; "
            f"border-left: 3px solid {primary}; border-radius: 7px; }}"
            f"#bgJobCard QLabel {{ color: {text}; font-size: 11px; "
            "background: transparent; border: none; }"
            f"#bgJobCancel {{ background: transparent; border: 1px solid {border}; "
            f"color: {secondary}; border-radius: 4px; padding: 1px 7px; font-size: 10px; }}"
            f"#bgJobCancel:hover {{ border-color: {primary}; color: {text}; }}"
            f"QProgressBar {{ background: {border}; border: none; border-radius: 2px; }}"
            f"QProgressBar::chunk {{ background: {primary}; border-radius: 2px; }}"
        )
        self.title_label.setStyleSheet(
            f"color: {text}; font-weight: 700; font-size: 11px; "
            "background: transparent; border: none;"
        )
        self.status_label.setStyleSheet(
            f"color: {secondary}; font-size: 10px; "
            "background: transparent; border: none;"
        )


class BackgroundTasksWidget(QWidget):
    """Stack of active background-job cards anchored inside ``CornerOverlayHost``."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        manager: BackgroundTaskManager | None = None,
        on_layout_changed=None,
    ) -> None:
        super().__init__(parent)
        self._manager = manager or get_background_task_manager()
        self._on_layout_changed = on_layout_changed
        self._cards: dict[str, _JobCard] = {}

        self.setFixedWidth(_CARD_WIDTH)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Maximum)

        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(6)

        self._manager.jobAdded.connect(self._on_job_added)
        self._manager.jobUpdated.connect(self._on_job_updated)
        self._manager.jobFinished.connect(self._on_job_finished)

        for job in self._manager.active_jobs():
            self._add_card(job)
        self._sync_visibility()

    def _add_card(self, job: BackgroundJob) -> None:
        if job.id in self._cards:
            self._cards[job.id].update_job(job)
            return
        card = _JobCard(job, self._manager.cancel_job, self)
        self._cards[job.id] = card
        self._layout.addWidget(card)
        card.show()

    def _on_job_added(self, job: BackgroundJob) -> None:
        self._add_card(job)
        self._sync_visibility()

    def _on_job_updated(self, job: BackgroundJob) -> None:
        card = self._cards.get(job.id)
        if card is not None:
            card.update_job(job)
        else:
            self._add_card(job)
        self._sync_visibility()

    def _on_job_finished(self, job: BackgroundJob) -> None:
        card = self._cards.pop(job.id, None)
        if card is not None:
            self._layout.removeWidget(card)
            card.deleteLater()
        self._sync_visibility()

    def _sync_visibility(self) -> None:
        has_jobs = bool(self._cards)
        self.setVisible(has_jobs)
        if has_jobs:
            self.adjustSize()
            self.raise_()
        if self._on_layout_changed is not None:
            self._on_layout_changed()

    def card_count(self) -> int:
        return len(self._cards)

    def refresh_theme(self, tokens: dict | None = None) -> None:
        for card in self._cards.values():
            card.refresh_theme(tokens)
