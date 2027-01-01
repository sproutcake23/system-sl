"""Daily Intel window for THE SYSTEM.

Aether-styled, card-based briefing with sections, feedback controls and an
embeddable News preferences page. All external article text is rendered as
plain text and never interpreted as HTML.
"""

from __future__ import annotations

import html
from datetime import datetime
from typing import Optional

from PySide6.QtCore import QPoint, QRect, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from system_sl.frontend.gui.icons import get_icon
from system_sl.frontend.gui.theme import get_current_theme_tokens
from system_sl.frontend.gui.toast import show_toast
from system_sl.intel.briefing import BriefingService, get_intel_service
from system_sl.intel.topics import TOPICS
from system_sl.services.intel_scheduler import IntelRefreshWorker
from system_sl.utils.worker_threads import run_in_background

SECTION_META = (
    ("goals", "01", "Relevant to Your Journey", "Intelligence aligned with your active goals and long-term direction."),
    ("tasks", "02", "Relevant to Your Active Quests", "Developments connected to the work currently on your board."),
    ("general", "03", "Beyond Your Horizon", "Important discoveries and industry shifts worth knowing, even outside your path."),
)

# Four semantic blocks replace the legacy three sections when a briefing has
# them. Each block is an intersection of goal alignment and technicality.
BLOCK_SECTION_META = (
    ("aligned_technical", "01", "Aligned · Technical", "Matches your goals or work, and is technical."),
    ("aligned_nontechnical", "02", "Aligned · Non-technical", "Matches your goals or work, outside technical fields."),
    ("exploring_technical", "03", "Exploring · Technical", "Outside your goals for now, but technical and worth exploring."),
    ("exploring_nontechnical", "04", "Exploring · Non-technical", "Wider horizon: non-technical developments beyond your path."),
)

CONTENT_STATUS_META = {
    "full": (
        "FULL ARTICLE",
        "Full article text was extracted and used for this summary.",
        "intelMeta",
    ),
    "excerpt": (
        "RSS EXCERPT",
        "Only the feed excerpt was available. Details beyond it may be missing.",
        "intelMeta",
    ),
    "failed": (
        "EXTRACTION FAILED",
        "Full-text extraction failed. The summary uses the RSS excerpt.",
        "intelWarning",
    ),
    "blocked": (
        "ACCESS RESTRICTED",
        "The publisher restricts access. The summary uses the RSS excerpt.",
        "intelWarning",
    ),
}


def _button_text(text: str) -> str:
    """Escape ampersands so they are shown literally, not as Qt mnemonics."""
    return text.replace("&", "&&")


def _tooltip_text(value: object) -> str:
    """Keep feed/server text literal in tooltips instead of rich text."""
    return html.escape(str(value or ""), quote=False)


def _clean(value: object, fallback: str = "") -> str:
    if value is None:
        return fallback
    text = str(value)
    text = " ".join(text.split())
    return text or fallback


def _format_timestamp(value: object) -> str:
    if not isinstance(value, str) or not value:
        return "Not yet"
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone()
        return parsed.strftime("%d %b %Y, %H:%M")
    except (ValueError, TypeError):
        return "Not yet"


def _format_date(value: object) -> str:
    if not isinstance(value, str) or not value:
        return datetime.now().strftime("%A, %d %B %Y")
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.strftime("%A, %d %B %Y")
    except (ValueError, TypeError):
        return value


def _label(text: str, object_name: str, *, wrap: bool = True) -> QLabel:
    label = QLabel(text)
    label.setObjectName(object_name)
    label.setWordWrap(wrap)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
    return label


class _FlowLayout(QLayout):
    """Left-to-right wrapping layout with even gaps, used for topic pills."""

    def __init__(self, parent=None, spacing: int = 6) -> None:
        super().__init__(parent)
        self._items = []
        self.setContentsMargins(0, 0, 0, 0)
        self.setSpacing(spacing)

    def addItem(self, item) -> None:  # noqa: N802 - Qt override
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int):  # noqa: N802 - Qt override
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index: int):  # noqa: N802 - Qt override
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def expandingDirections(self):  # noqa: N802 - Qt override
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:  # noqa: N802 - Qt override
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802 - Qt override
        return self._do_layout(QRect(0, 0, width, 0), test_only=True)

    def setGeometry(self, rect: QRect) -> None:  # noqa: N802 - Qt override
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt override
        return self.minimumSize()

    def minimumSize(self) -> QSize:  # noqa: N802 - Qt override
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        margins = self.contentsMargins()
        size += QSize(
            margins.left() + margins.right(),
            margins.top() + margins.bottom(),
        )
        return size

    def _do_layout(self, rect: QRect, *, test_only: bool) -> int:
        margins = self.contentsMargins()
        effective = rect.adjusted(
            margins.left(), margins.top(), -margins.right(), -margins.bottom()
        )
        spacing = self.spacing()
        x = effective.x()
        y = effective.y()
        line_height = 0
        for item in self._items:
            hint = item.sizeHint()
            next_x = x + hint.width() + spacing
            if (
                next_x - spacing > effective.right() + 1
                and line_height > 0
            ):
                x = effective.x()
                y += line_height + spacing
                next_x = x + hint.width() + spacing
                line_height = 0
            if not test_only:
                item.setGeometry(QRect(QPoint(x, y), hint))
            x = next_x
            line_height = max(line_height, hint.height())
        return y + line_height - rect.y() + margins.bottom()


class ArticleCard(QFrame):
    """One article, with explanation, relevance and feedback controls."""

    feedback_requested = Signal(str, str, str)
    quest_requested = Signal(str)

    def __init__(self, entry: dict, service: BriefingService, parent=None) -> None:
        super().__init__(parent)
        self.entry = entry if isinstance(entry, dict) else {}
        self.article = self.entry.get("article") if isinstance(self.entry.get("article"), dict) else {}
        self.score = self.entry.get("score") if isinstance(self.entry.get("score"), dict) else {}
        self.summary = self.entry.get("summary") if isinstance(self.entry.get("summary"), dict) else {}
        self.service = service
        self.setObjectName("intelCard")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(6)

        header = QHBoxLayout()
        header.setSpacing(8)
        category = _clean(self.article.get("category"), "General Technology")
        badge = _label(category.upper(), "intelBadge", wrap=False)
        badge.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        header.addWidget(badge)
        header.addStretch(1)
        relevance = int(round(float(self.score.get("R") or 0)))
        match = _label(f"{relevance}% relevance", "intelRelevance", wrap=False)
        match.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        header.addWidget(match)
        root.addLayout(header)

        title = _label(_clean(self.article.get("title"), "Untitled update"), "intelTitle")
        title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        root.addWidget(title)

        source = _clean(self.article.get("source_name"), "Unknown source")
        published = _format_timestamp(self.article.get("published_at"))
        meta = _label(f"{source}  ·  {published}", "intelMeta")
        root.addWidget(meta)

        status = str(self.article.get("content_status") or self.summary.get("content_status") or "")
        label_text, tooltip, object_name = CONTENT_STATUS_META.get(
            status, ("", "", "intelMeta")
        )
        if label_text:
            status_label = _label(label_text, object_name, wrap=False)
            status_label.setToolTip(tooltip)
            status_label.setSizePolicy(
                QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred
            )
            root.addWidget(status_label)

        badges: list[str] = []
        block_label = _clean(self.score.get("block_label") or self.entry.get("block"))
        if block_label:
            badges.append(block_label)
        goal_fit = self.score.get("goal_fit")
        matched_goal = _clean(self.score.get("matched_goal"))
        try:
            fit_value = float(goal_fit or 0)
        except (TypeError, ValueError):
            fit_value = 0.0
        if matched_goal and fit_value > 0:
            badges.append(f"{fit_value:.0f}% goal fit")
        if self.article.get("outside_domains"):
            badges.append("OUTSIDE YOUR DOMAINS")
        if badges:
            root.addWidget(_label("  ·  ".join(badges), "intelBadge"))
        if matched_goal:
            root.addWidget(_label(f"Matched goal: {matched_goal}", "intelMeta"))

        self._add_block(root, "WHAT HAPPENED", _clean(self.summary.get("what_happened")), "intelBody")
        self._add_block(root, "WHY IT MATTERS", _clean(self.summary.get("why_it_matters")), "intelWhy")
        self._add_block(root, "WHAT YOU CAN LEARN", _clean(self.summary.get("what_can_you_learn")), "intelBody")
        self._add_block(root, "POTENTIAL ACTION", _clean(self.summary.get("potential_action")), "intelBody")

        reasons = self.entry.get("explanation") or " · ".join(self.score.get("reasons", [])[:3])
        if reasons:
            root.addWidget(_label(_clean(reasons), "intelReason"))

        story = self.entry.get("story") if isinstance(self.entry.get("story"), dict) else {}
        coverage = story.get("coverage") if isinstance(story.get("coverage"), list) else []
        coverage = [item for item in coverage if isinstance(item, dict)]
        if coverage:
            publisher_count = len({item.get("source_name") for item in coverage}) + 1
            root.addWidget(
                _label(
                    f"ALSO COVERED BY {publisher_count} PUBLISHERS",
                    "intelKicker",
                )
            )
            for item in coverage[:6]:
                name = _clean(item.get("source_name"), "Another source")
                title = _clean(item.get("title"), "Coverage")
                button = QPushButton(_button_text(f"{name} · {title}"))
                button.setObjectName("intelAction")
                button.setIcon(get_icon("external_link"))
                button.setToolTip(_tooltip_text(item.get("url")))
                button.setCursor(Qt.CursorShape.PointingHandCursor)
                button.clicked.connect(
                    lambda _checked=False, url=item.get("url"): self._open_url(url)
                )
                root.addWidget(button)

        actions = QHBoxLayout()
        actions.setSpacing(4)

        read_button = QPushButton("Read")
        read_button.setObjectName("intelAction")
        read_button.setIcon(get_icon("external_link"))
        read_button.setToolTip("Read the original article")
        read_button.setCursor(Qt.CursorShape.PointingHandCursor)
        read_button.clicked.connect(self._open_article)
        actions.addWidget(read_button)

        state = self.service.feedback_state(self.article.get("id", "")) if self.article.get("id") else {}
        for action, label, icon, tooltip in (
            ("like", "Like", "like", "More stories in this block (like this)"),
            ("dislike", "Dislike", "dislike", "Fewer in this block; show the opposite block instead"),
            ("save", "Save", "save", "Save for later"),
            ("known", "Known", "known", "Mark as already known"),
        ):
            button = QPushButton(label)
            button.setObjectName("intelAction")
            button.setIcon(get_icon(icon))
            button.setCheckable(True)
            button.setChecked(bool(state.get({"like": "liked", "dislike": "disliked", "save": "saved", "known": "known"}[action])))
            button.setToolTip(tooltip)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.clicked.connect(lambda _checked=False, name=action: self._emit_feedback(name))
            actions.addWidget(button)

        mute_button = QPushButton("Mute topic")
        mute_button.setObjectName("intelAction")
        mute_button.setIcon(get_icon("topic"))
        mute_button.setToolTip(_tooltip_text(f"Show fewer articles about {category}"))
        mute_button.setCursor(Qt.CursorShape.PointingHandCursor)
        mute_button.clicked.connect(lambda: self._emit_feedback("topic_not_interested"))
        actions.addWidget(mute_button)

        quest_button = QPushButton("Add quest")
        quest_button.setObjectName("intelAction")
        quest_button.setIcon(get_icon("tasks"))
        quest_button.setToolTip("Add this article as an active quest (asks for confirmation)")
        quest_button.setCursor(Qt.CursorShape.PointingHandCursor)
        quest_button.clicked.connect(self._request_quest)
        actions.addWidget(quest_button)

        actions.addStretch(1)
        root.addLayout(actions)

    def _add_block(self, layout: QVBoxLayout, heading: str, text: str, object_name: str) -> None:
        if not text:
            return
        layout.addWidget(_label(heading, "intelKicker"))
        layout.addWidget(_label(text, object_name))

    def _open_article(self) -> None:
        self._open_url(self.article.get("url"))

    @staticmethod
    def _open_url(url: object) -> None:
        if isinstance(url, str) and url.startswith(("http://", "https://")):
            QDesktopServices.openUrl(QUrl(url))

    def _emit_feedback(self, action: str) -> None:
        article_id = self.article.get("id")
        if not isinstance(article_id, str) or not article_id:
            return
        self.feedback_requested.emit(article_id, action, _clean(self.article.get("category")))

    def _request_quest(self) -> None:
        title = _clean(self.article.get("title"))
        if title:
            self.quest_requested.emit(title)


class SourceEditorDialog(QDialog):
    """Add a custom RSS/Atom source without editing Python code."""

    def __init__(self, service: BriefingService, parent=None) -> None:
        super().__init__(parent)
        self.service = service
        self.setWindowTitle("Add News Source")
        self.setMinimumWidth(520)

        root = QVBoxLayout(self)
        root.setSpacing(10)
        root.addWidget(
            _label(
                "Only public RSS or Atom feeds are supported. Full articles are "
                "fetched later, and only for stories chosen for a briefing.",
                "intelMeta",
            )
        )

        form = QFormLayout()
        form.setSpacing(8)

        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("Example Engineering Blog")
        form.addRow("Name", self.name_edit)

        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText("https://example.com/feed.xml")
        form.addRow("Feed URL", self.url_edit)

        self.homepage_edit = QLineEdit()
        self.homepage_edit.setPlaceholderText("Optional; inferred from the feed URL")
        form.addRow("Homepage", self.homepage_edit)

        self.category_combo = QComboBox()
        self.category_combo.setEditable(True)
        self.category_combo.addItems(TOPICS)
        form.addRow("Category", self.category_combo)

        self.type_combo = QComboBox()
        self.type_combo.addItems(["rss", "atom"])
        form.addRow("Feed type", self.type_combo)

        self.reliability_spin = QSpinBox()
        self.reliability_spin.setRange(0, 100)
        self.reliability_spin.setValue(70)
        self.reliability_spin.setToolTip(
            "Publisher credibility. This is a stable classification, not a "
            "measure of whether the feed answered recently."
        )
        form.addRow("Reliability", self.reliability_spin)

        self.interval_spin = QSpinBox()
        self.interval_spin.setRange(0, 7 * 24 * 60)
        self.interval_spin.setSingleStep(15)
        self.interval_spin.setSpecialValueText("Use the global default")
        self.interval_spin.setSuffix(" min")
        self.interval_spin.setToolTip("0 keeps the global fetch interval from settings.")
        form.addRow("Update interval", self.interval_spin)

        self.extract_check = QCheckBox("Allow full article extraction for this source")
        self.extract_check.setChecked(True)
        form.addRow("", self.extract_check)

        root.addLayout(form)

        self._buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        self._buttons.accepted.connect(self._save)
        self._buttons.rejected.connect(self.reject)
        root.addWidget(self._buttons)
        self._closed = False

    def done(self, result: int) -> None:
        self._closed = True
        super().done(result)

    def _save(self) -> None:
        payload = {
            "name": self.name_edit.text(),
            "url": self.url_edit.text(),
            "homepage": self.homepage_edit.text() or None,
            "category": self.category_combo.currentText(),
            "type": self.type_combo.currentText(),
            "reliability": self.reliability_spin.value(),
            "interval_minutes": self.interval_spin.value() or None,
            "extract": self.extract_check.isChecked(),
        }
        save_btn = self._buttons.button(QDialogButtonBox.StandardButton.Save)
        if save_btn is not None:
            save_btn.setEnabled(False)

        def _done(_res=None) -> None:
            if self._closed:
                return
            self.accept()

        def _fail(error: str) -> None:
            if self._closed:
                return
            if save_btn is not None:
                save_btn.setEnabled(True)
            show_toast(self.parentWidget() or self, error, level="warning", title="Could not add source")

        run_in_background(
            lambda: self.service.add_source(payload),
            on_result=_done,
            on_error=_fail,
        )


class IntelPreferencesPage(QWidget):
    """Embeddable News settings page: enable/disable, topics, sources and reset."""

    preferences_changed = Signal()

    def __init__(self, service: BriefingService | None = None, parent=None) -> None:
        super().__init__(parent)
        self.service = service or get_intel_service()
        self._topic_checks: dict[str, QCheckBox] = {}
        self._source_checks: dict[str, QCheckBox] = {}
        self._shutdown = False

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        intro = _label(
            "Choose what the SYSTEM should watch. Personalization from your active goals and quests "
            "is optional; general discovery works on its own.",
            "intelMeta",
        )
        root.addWidget(intro)

        self.enabled_check = QCheckBox("Enable Daily Intel")
        root.addWidget(self.enabled_check)

        self.ai_summaries_check = QCheckBox("Use AI summaries")
        self.ai_summaries_check.setToolTip(
            "Send article text to your configured chatbot provider for a written summary.\n"
            "Goal and quest context is only sent when the provider runs on this machine."
        )
        root.addWidget(self.ai_summaries_check)
        root.addWidget(
            _label(
                "AI summaries are optional. When off, Daily Intel uses a local, factual summary "
                "and never contacts a model provider.",
                "intelMeta",
            )
        )

        exploration_row = QHBoxLayout()
        exploration_row.addWidget(_label("Outside-domain exploration", "intelMeta"))
        self.exploration_spin = QSpinBox()
        self.exploration_spin.setRange(10, 15)
        self.exploration_spin.setSuffix("%")
        self.exploration_spin.setValue(12)
        self.exploration_spin.setToolTip(
            "Share of the briefing reserved for sources outside the ones you follow (10-15%)."
        )
        exploration_row.addWidget(self.exploration_spin)
        exploration_row.addStretch(1)
        root.addLayout(exploration_row)

        self.goal_remote_check = QCheckBox(
            "Allow sending goal titles to the configured remote LLM when picking sources"
        )
        self.goal_remote_check.setToolTip(
            "Local LLMs are always allowed. Remote providers only receive goal/work titles, "
            "never browsing activity."
        )
        root.addWidget(self.goal_remote_check)

        goal_row = QHBoxLayout()
        goal_row.addWidget(_label("Goal-based sources", "settingsHeading"))
        goal_row.addStretch(1)
        self._pick_button = QPushButton("Pick sources from goals")
        self._pick_button.setObjectName("intelAction")
        self._pick_button.setIcon(get_icon("success"))
        self._pick_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._pick_button.clicked.connect(self._pick_goal_sources)
        goal_row.addWidget(self._pick_button)
        root.addLayout(goal_row)

        self.plan_label = _label("", "intelMeta")
        root.addWidget(self.plan_label)

        suggest_row = QHBoxLayout()
        self.suggest_edit = QLineEdit()
        self.suggest_edit.setPlaceholderText("Suggest a source: feed URL, domain or publication name")
        suggest_row.addWidget(self.suggest_edit, stretch=1)
        self._suggest_button = QPushButton("Suggest")
        self._suggest_button.setObjectName("intelAction")
        self._suggest_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._suggest_button.clicked.connect(self._suggest_source)
        suggest_row.addWidget(self._suggest_button)
        root.addLayout(suggest_row)

        root.addWidget(_label("Preferred topics", "settingsHeading"))
        topics_grid = QGridLayout()
        topics_grid.setHorizontalSpacing(8)
        topics_grid.setVerticalSpacing(4)
        for index, topic in enumerate(TOPICS):
            check = QCheckBox(_button_text(topic))
            self._topic_checks[topic] = check
            topics_grid.addWidget(check, index // 2, index % 2)
        root.addLayout(topics_grid)

        source_header = QHBoxLayout()
        source_header.addWidget(_label("News sources", "settingsHeading"))
        source_header.addStretch(1)
        add_source_button = QPushButton("Add source")
        add_source_button.setObjectName("intelAction")
        add_source_button.setIcon(get_icon("success"))
        add_source_button.setToolTip("Register another RSS or Atom feed")
        add_source_button.setCursor(Qt.CursorShape.PointingHandCursor)
        add_source_button.clicked.connect(self._add_source)
        source_header.addWidget(add_source_button)
        root.addLayout(source_header)

        self.source_summary = _label("", "intelMeta", wrap=False)
        root.addWidget(self.source_summary)

        source_scroll = QScrollArea()
        source_scroll.setWidgetResizable(True)
        source_scroll.setFrameShape(QFrame.Shape.NoFrame)
        source_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # Bounded so the Settings scroll area owns page-level scrolling.
        source_scroll.setMinimumHeight(140)
        source_scroll.setMaximumHeight(280)
        source_widget = QWidget()
        self._source_layout = QVBoxLayout(source_widget)
        self._source_layout.setContentsMargins(0, 0, 0, 0)
        self._source_layout.setSpacing(4)
        self._rebuild_sources()
        source_scroll.setWidget(source_widget)
        root.addWidget(source_scroll)

        actions = QHBoxLayout()
        self.save_button = QPushButton("Save")
        self.save_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.save_button.clicked.connect(self._save)
        actions.addWidget(self.save_button)
        reset_button = QPushButton("Reset News Preferences")
        reset_button.clicked.connect(self._reset_preferences)
        actions.addWidget(reset_button)
        actions.addStretch(1)
        root.addLayout(actions)

        self.reload()

    def _rebuild_sources(self) -> None:
        """Repaint the source rows from the current registry and health data."""
        while self._source_layout.count():
            item = self._source_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

        self._source_checks = {}
        catalog = self.service.source_catalog()
        unhealthy = 0
        for source in catalog:
            health = source.get("health") if isinstance(source.get("health"), dict) else {}
            availability = str(health.get("availability") or "unknown")
            if availability == "unavailable":
                unhealthy += 1

            row = QWidget()
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(8)

            check = QCheckBox(_button_text(source.get("name") or source.get("id") or "Source"))
            check.setToolTip(_tooltip_text(source.get("url", "")))
            self._source_checks[str(source["id"])] = check
            row_layout.addWidget(check)

            interval = source.get("interval_minutes")
            detail = (
                f"reliability {source.get('reliability')} · "
                f"{str(source.get('type') or 'rss').upper()} · "
                f"every {interval} min · {availability}"
            )
            rate = health.get("success_rate")
            if isinstance(rate, (int, float)):
                detail += f" · {rate:.0%} success"
            info = _label(detail, "intelMeta", wrap=False)
            info.setToolTip(
                _tooltip_text(
                    "Last success: "
                    + _format_timestamp(health.get("last_success"))
                    + ("\n" + str(health.get("last_error")) if health.get("last_error") else "")
                )
            )
            row_layout.addWidget(info, stretch=1)

            remove = QPushButton("Remove")
            remove.setObjectName("intelAction")
            remove.setToolTip(_tooltip_text(f"Remove {source.get('name')} from the source registry"))
            remove.setCursor(Qt.CursorShape.PointingHandCursor)
            remove.clicked.connect(
                lambda _checked=False, source_id=str(source["id"]): self._remove_source(
                    source_id
                )
            )
            row_layout.addWidget(remove)

            self._source_layout.addWidget(row)
        self._source_layout.addStretch(1)

        if unhealthy:
            self.source_summary.setText(
                f"{unhealthy} source{'s' if unhealthy != 1 else ''} temporarily unavailable; "
                "they will be retried automatically."
            )
        else:
            self.source_summary.setText(
                f"{len(catalog)} sources registered. Fetching follows each source's own interval."
            )

    def _add_source(self) -> None:
        dialog = SourceEditorDialog(self.service, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._rebuild_sources()
            self._reload()

    def shutdown(self) -> None:
        """Ignore late results from background Suggest/Pick callbacks."""
        self._shutdown = True

    def reload(self) -> None:
        """Refresh controls and the source list from current config/registry."""
        self._reload()
        self._rebuild_sources()

    def _pick_goal_sources(self) -> None:
        self._pick_button.setEnabled(False)
        self._pick_button.setText("Picking…")

        def _done(plan) -> None:
            if self._shutdown:
                return
            self._pick_button.setEnabled(True)
            self._pick_button.setText("Pick sources from goals")
            domains = plan.get("domains") if isinstance(plan, dict) else []
            skipped = str(plan.get("skipped") or "") if isinstance(plan, dict) else ""
            if not domains and skipped:
                show_toast(
                    self.parentWidget() or self,
                    f"No domains picked ({skipped}).",
                    level="info",
                    title="Goal-based sources",
                )
            self._rebuild_sources()
            self._reload()

        def _fail(error: str) -> None:
            if self._shutdown:
                return
            self._pick_button.setEnabled(True)
            self._pick_button.setText("Pick sources from goals")
            show_toast(self.parentWidget() or self, error, level="warning", title="Could not pick sources")

        run_in_background(
            lambda: self.service.plan_sources(force=True),
            on_result=_done,
            on_error=_fail,
        )

    def _suggest_source(self) -> None:
        query = self.suggest_edit.text().strip()
        if not query:
            return
        self._suggest_button.setEnabled(False)
        self._suggest_button.setText("Searching…")

        def _resolve():
            result = self.service.suggest_source(query)
            if not result or not isinstance(result.get("payload"), dict):
                return None
            self.service.add_source(result["payload"])
            return result["payload"]

        def _done(payload) -> None:
            if self._shutdown:
                return
            self._suggest_button.setEnabled(True)
            self._suggest_button.setText("Suggest")
            if payload is None:
                show_toast(
                    self.parentWidget() or self,
                    "Could not resolve that to a working RSS/Atom feed. Try a feed URL or domain.",
                    level="info",
                    title="Source not found",
                )
                return
            self.suggest_edit.clear()
            self._rebuild_sources()
            self._reload()

        def _fail(error: str) -> None:
            if self._shutdown:
                return
            self._suggest_button.setEnabled(True)
            self._suggest_button.setText("Suggest")
            show_toast(self.parentWidget() or self, error, level="warning", title="Could not add source")

        run_in_background(_resolve, on_result=_done, on_error=_fail)

    def _show_plan(self) -> None:
        try:
            plan = self.service.store.load_source_plan()
        except Exception:
            plan = {}
        domains = plan.get("domains") if isinstance(plan, dict) else []
        lines = []
        for item in domains[:6] if isinstance(domains, list) else []:
            if not isinstance(item, dict):
                continue
            status = "added" if item.get("source_id") else "no feed found"
            reason = str(item.get("reason") or "").strip()
            lines.append(
                f"{item.get('domain', '')} ({status})" + (f" — {reason}" if reason else "")
            )
        self.plan_label.setText("\n".join(lines))
        self.plan_label.setVisible(bool(lines))

    def _remove_source(self, source_id: str) -> None:
        answer = QMessageBox.question(
            self,
            "Remove News Source",
            "Remove this source from Daily Intel?\n"
            "Articles already saved in your briefing are not deleted.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            self.service.remove_source(source_id)
        except Exception as exc:  # noqa: BLE001 - removal must not crash the dialog
            show_toast(self.parentWidget() or self, str(exc), level="warning", title="Could not remove source")
            return
        self._rebuild_sources()
        self._reload()

    def _reload(self) -> None:
        config = self.service.get_config()
        self.enabled_check.setChecked(bool(config.get("enabled", False)))
        self.ai_summaries_check.setChecked(bool(config.get("ai_summaries", False)))
        self.exploration_spin.setValue(int(config.get("exploration_percent", 12)))
        self.goal_remote_check.setChecked(bool(config.get("goal_source_remote_consent", False)))
        self._show_plan()
        preferred = set(config.get("preferred_topics", []))
        for topic, check in self._topic_checks.items():
            check.setChecked(topic in preferred)
        catalog = {source["id"]: source for source in self.service.source_catalog()}
        for source_id, check in self._source_checks.items():
            check.setChecked(bool(catalog.get(source_id, {}).get("enabled", False)))

    def _save(self) -> None:
        self.service.set_enabled(self.enabled_check.isChecked())
        self.service.set_ai_summaries(self.ai_summaries_check.isChecked())
        self.service.set_exploration_percent(self.exploration_spin.value())
        self.service.set_goal_source_remote_consent(self.goal_remote_check.isChecked())
        self.service.set_preferred_topics(
            [topic for topic, check in self._topic_checks.items() if check.isChecked()]
        )
        for source_id, check in self._source_checks.items():
            self.service.set_source_enabled(source_id, check.isChecked())
        show_toast(
            self.window() or self,
            "News preferences saved.",
            level="success",
            title="News",
        )
        self.preferences_changed.emit()

    def _reset_preferences(self) -> None:
        answer = QMessageBox.question(
            self,
            "Reset News Preferences",
            "Clear your likes, dislikes, saved articles and topic choices?\n"
            "Your goals and quests will not be changed.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.service.reset_preferences()
            self.reload()


class DailyIntelWindow(QWidget):
    """Main Daily Intel window."""

    tasks_requested = Signal()
    goals_requested = Signal()
    settings_requested = Signal()
    news_settings_requested = Signal()
    enabled_changed = Signal(bool)

    def __init__(self, service: BriefingService | None = None, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Daily Intel")
        if parent is None:
            # An embedded tab must not force the main window to be this large.
            self.setMinimumSize(900, 620)
            self.resize(980, 760)

        self.service = service or get_intel_service()
        self._briefing: Optional[dict] = None
        self._worker: Optional[IntelRefreshWorker] = None
        self._saved_only = False
        self._tokens = get_current_theme_tokens()

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)

        header = QHBoxLayout()
        header.setSpacing(8)
        title_block = QVBoxLayout()
        title_block.setSpacing(2)
        title_block.addWidget(_label("DAILY INTEL", "intelHeading", wrap=False))
        self.date_label = _label(_format_date(None), "intelDate", wrap=False)
        title_block.addWidget(self.date_label)
        self.last_updated_label = _label("Not yet updated", "intelMeta", wrap=False)
        title_block.addWidget(self.last_updated_label)
        header.addLayout(title_block)
        header.addStretch(1)

        self.saved_button = QPushButton("Saved")
        self.saved_button.setObjectName("intelAction")
        self.saved_button.setIcon(get_icon("saved_filter"))
        self.saved_button.setCheckable(True)
        self.saved_button.setToolTip("Show only articles saved for later")
        self.saved_button.clicked.connect(self._toggle_saved)
        header.addWidget(self.saved_button)

        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.setIcon(get_icon("refresh"))
        self.refresh_button.clicked.connect(self._manual_refresh)
        header.addWidget(self.refresh_button)

        self.preferences_button = QPushButton(_button_text("Sources & Topics"))
        self.preferences_button.setIcon(get_icon("settings"))
        self.preferences_button.clicked.connect(self._open_preferences)
        header.addWidget(self.preferences_button)
        root.addLayout(header)

        self.topic_container = QWidget()
        self.topic_container.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        topic_layout = QVBoxLayout(self.topic_container)
        topic_layout.setContentsMargins(0, 0, 0, 0)
        topic_layout.setSpacing(6)
        topic_layout.addWidget(_label("Your topics", "intelMeta", wrap=False))
        self.topic_layout = _FlowLayout(spacing=6)
        topic_layout.addLayout(self.topic_layout)
        root.addWidget(self.topic_container)
        self._topic_buttons: dict[str, QPushButton] = {}
        self._topic_timer = QTimer(self)
        self._topic_timer.setSingleShot(True)
        self._topic_timer.setInterval(450)
        self._topic_timer.timeout.connect(self._rebuild_after_topic_change)
        self._refresh_topic_chips()

        self.suggestion = QFrame()
        self.suggestion.setObjectName("intelSuggestion")
        suggestion_layout = QHBoxLayout(self.suggestion)
        suggestion_layout.setContentsMargins(10, 8, 10, 8)
        suggestion_layout.setSpacing(8)
        self.suggestion_label = _label("", "intelSuggestionText")
        suggestion_layout.addWidget(self.suggestion_label, stretch=1)
        self.goals_button = QPushButton("Open Goals")
        self.goals_button.setObjectName("intelAction")
        self.goals_button.setIcon(get_icon("success"))
        self.goals_button.clicked.connect(self.goals_requested.emit)
        suggestion_layout.addWidget(self.goals_button)
        self.quests_button = QPushButton("Open Quests")
        self.quests_button.setObjectName("intelAction")
        self.quests_button.setIcon(get_icon("tasks"))
        self.quests_button.clicked.connect(self.tasks_requested.emit)
        suggestion_layout.addWidget(self.quests_button)
        self.suggestion.setVisible(False)
        root.addWidget(self.suggestion)

        self.warning_label = _label("", "intelWarning")
        self.warning_label.setVisible(False)
        root.addWidget(self.warning_label)

        self.progress = QProgressBar()
        self.progress.setObjectName("intelProgress")
        self.progress.setRange(0, 0)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(4)
        self.progress.setVisible(False)
        root.addWidget(self.progress)

        self.state_card = QFrame()
        self.state_card.setObjectName("intelStateCard")
        state_card_layout = QVBoxLayout(self.state_card)
        state_card_layout.setContentsMargins(24, 28, 24, 28)
        state_card_layout.setSpacing(12)
        state_card_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.state_label = _label("", "intelState")
        self.state_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.state_label.setWordWrap(True)
        self.state_label.setVisible(False)
        state_card_layout.addWidget(self.state_label)

        self.state_actions = QWidget()
        state_layout = QHBoxLayout(self.state_actions)
        state_layout.setContentsMargins(0, 0, 0, 0)
        state_layout.setSpacing(6)
        self.retry_button = QPushButton("Retry")
        self.retry_button.setObjectName("intelAction")
        self.retry_button.setIcon(get_icon("refresh"))
        self.retry_button.clicked.connect(self._manual_refresh)
        self.enable_button = QPushButton("Enable Daily Intel")
        self.enable_button.setObjectName("intelEnablePrimary")
        self.enable_button.setIcon(get_icon("success", role="sys_color_on_primary"))
        self.enable_button.setCursor(Qt.PointingHandCursor)
        self.enable_button.clicked.connect(self._enable_daily_intel)
        self.state_preferences_button = QPushButton(_button_text("Sources & Topics"))
        self.state_preferences_button.setObjectName("intelAction")
        self.state_preferences_button.setIcon(get_icon("settings"))
        self.state_preferences_button.clicked.connect(self._open_preferences)
        state_layout.addStretch(1)
        state_layout.addWidget(self.retry_button)
        state_layout.addWidget(self.enable_button)
        state_layout.addWidget(self.state_preferences_button)
        state_layout.addStretch(1)
        self.state_actions.setVisible(False)
        state_card_layout.addWidget(self.state_actions)
        root.addWidget(self.state_card)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.content = QWidget()
        self.content_layout = QVBoxLayout(self.content)
        self.content_layout.setContentsMargins(0, 0, 0, 0)
        self.content_layout.setSpacing(14)
        self.content_layout.addStretch(1)
        self.scroll.setWidget(self.content)
        root.addWidget(self.scroll, stretch=1)

        self._load_initial()

    # ------------------------------------------------------------------
    # Loading and rendering
    # ------------------------------------------------------------------

    def reload(self) -> None:
        """Re-read configuration and cached data (used after Settings changes)."""
        self._refresh_topic_chips()
        if not self.service.get_config().get("enabled", False):
            self._briefing = None
            self._show_disabled()
            return
        self._load_initial()

    def _load_initial(self) -> None:
        config = self.service.get_config()
        if not config.get("enabled", False):
            self._show_disabled()
            return
        cached = self.service.get_cached_briefing()
        if cached:
            self._render(cached)
            if cached.get("date") != self.service.today():
                self._start_refresh(force=False, allow_network=True)
            return
        self._show_loading()
        self._start_refresh(force=False, allow_network=True)

    def _show_loading(self) -> None:
        self.warning_label.setVisible(False)
        self.state_card.setVisible(True)
        self.state_label.setText("Consulting trusted sources and preparing your briefing…")
        self.state_label.setVisible(True)
        self.progress.setVisible(True)
        self._set_state_buttons(retry=False, enable=False, preferences=False)
        self.scroll.setVisible(False)
        self.suggestion.setVisible(False)

    def _show_disabled(self) -> None:
        self._clear_content()
        self.progress.setVisible(False)
        self.warning_label.setVisible(False)
        self.state_card.setVisible(True)
        self.state_label.setText(
            "Daily Intel is turned off. Enable it to receive a daily briefing from trusted sources."
        )
        self.state_label.setVisible(True)
        self._set_state_buttons(retry=False, enable=True, preferences=True)
        self.scroll.setVisible(False)
        self.suggestion.setVisible(False)
        self.saved_button.setEnabled(False)

    def _show_empty(self, message: str) -> None:
        self._clear_content()
        self.progress.setVisible(False)
        self.state_card.setVisible(True)
        self.state_label.setText(message)
        self.state_label.setVisible(True)
        self._set_state_buttons(retry=True, enable=False, preferences=True)
        self.scroll.setVisible(False)

    def _show_error(self, message: str) -> None:
        self.progress.setVisible(False)
        self.state_card.setVisible(True)
        self.state_label.setText(f"Daily Intel could not be prepared. {message}")
        self.state_label.setVisible(True)
        self._set_state_buttons(retry=True, enable=False, preferences=True)

    def _set_state_buttons(self, *, retry: bool, enable: bool, preferences: bool) -> None:
        self.retry_button.setVisible(retry)
        self.enable_button.setVisible(enable)
        self.state_preferences_button.setVisible(preferences)
        self.state_actions.setVisible(retry or enable or preferences)

    def _render(self, briefing: dict) -> None:
        self._briefing = briefing
        self.saved_button.setEnabled(True)
        state = briefing.get("state", "ok")
        if state == "disabled":
            self._show_disabled()
            return

        # Remember the scroll position so a refresh (or a feedback click that
        # rebuilds the view) does not jump the reader back to the top.
        scroll_bar = self.scroll.verticalScrollBar()
        scroll_value = scroll_bar.value() if scroll_bar is not None else 0

        self.date_label.setText(_format_date(briefing.get("date")))
        self.last_updated_label.setText(f"Last updated: {_format_timestamp(briefing.get('generated_at'))}")

        warnings = [warning for warning in briefing.get("warnings", []) if isinstance(warning, str) and warning]
        if briefing.get("date") and briefing.get("date") != self.service.today():
            warnings.insert(0, f"Showing the last successful briefing from {briefing.get('date')}.")
        if warnings:
            self.warning_label.setText("  ·  ".join(dict.fromkeys(warnings)))
            self.warning_label.setVisible(True)
        else:
            self.warning_label.setVisible(False)

        blocks = briefing.get("blocks") if isinstance(briefing.get("blocks"), dict) else None
        if blocks:
            section_meta = BLOCK_SECTION_META
            entries_by_section = {
                key: self._visible_entries(blocks.get(key, [])) for key, _, _, _ in section_meta
            }
        else:
            sections = briefing.get("sections") if isinstance(briefing.get("sections"), dict) else {}
            section_meta = SECTION_META
            entries_by_section = {
                key: self._visible_entries(sections.get(key, [])) for key, _, _, _ in section_meta
            }
        total = sum(len(entries) for entries in entries_by_section.values())
        if total == 0:
            message = "No suitable intelligence found for your current preferences."
            if self._saved_only:
                message = "No saved articles in this briefing yet."
            self._show_empty(message)
            self._update_suggestion(briefing.get("meta", {}))
            return

        self._clear_content()
        self.progress.setVisible(False)
        self.state_card.setVisible(False)
        self.state_label.setVisible(False)
        self.state_actions.setVisible(False)
        self.scroll.setVisible(True)

        for key, number, title, subtitle in section_meta:
            entries = entries_by_section.get(key, [])
            if not entries:
                continue
            self.content_layout.addWidget(_label(f"{number}. {title}", "intelSection"))
            self.content_layout.addWidget(_label(subtitle, "intelSectionSub"))
            for entry in entries:
                card = ArticleCard(entry, self.service)
                card.feedback_requested.connect(self._on_feedback)
                card.quest_requested.connect(self._on_add_quest)
                self.content_layout.addWidget(card)
        self.content_layout.addStretch(1)
        self._update_suggestion(briefing.get("meta", {}))

        # Restore the scroll position once the layout has settled.
        if scroll_bar is not None and scroll_value > 0:
            QTimer.singleShot(0, lambda: scroll_bar.setValue(scroll_value))

    def _visible_entries(self, entries: object) -> list[dict]:
        if not isinstance(entries, list):
            return []
        visible: list[dict] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            article = entry.get("article") if isinstance(entry.get("article"), dict) else {}
            article_id = article.get("id")
            topic = article.get("category")
            if article_id and self.service.is_hidden(article_id, topic):
                continue
            if self._saved_only:
                if not article_id or not self.service.feedback_state(article_id).get("saved"):
                    continue
            visible.append(entry)
        return visible

    def _clear_content(self) -> None:
        while self.content_layout.count():
            item = self.content_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

    def _update_suggestion(self, meta: dict) -> None:
        meta = meta if isinstance(meta, dict) else {}
        has_goals = bool(meta.get("goals"))
        has_tasks = bool(meta.get("tasks"))
        if has_goals and has_tasks:
            self.suggestion.setVisible(False)
            return

        if not has_goals and not has_tasks:
            text = "Add goals and active quests to receive personalized intelligence."
        elif not has_goals:
            text = "Add goals to align this briefing with your long-term direction."
        else:
            text = "Add active quests to connect intelligence to the work in front of you."
        self.suggestion_label.setText(text)
        self.goals_button.setVisible(not has_goals)
        self.quests_button.setVisible(not has_tasks)
        self.suggestion.setVisible(True)

    # ------------------------------------------------------------------
    # Refresh and worker lifecycle
    # ------------------------------------------------------------------

    def _start_refresh(self, *, force: bool, allow_network: bool) -> None:
        if self._worker is not None and self._worker.isRunning():
            return
        if self._briefing is None:
            self._show_loading()
        self.refresh_button.setEnabled(False)
        self.refresh_button.setText("Refreshing…")
        self.progress.setVisible(True)

        worker = IntelRefreshWorker(self.service, force=force, allow_network=allow_network)
        worker.result.connect(self._on_result)
        worker.failed.connect(self._on_failed)
        worker.finished.connect(self._on_finished)
        self._worker = worker
        worker.start()

    def _on_result(self, briefing) -> None:
        if isinstance(briefing, dict):
            self._render(briefing)

    def _on_failed(self, message: str) -> None:
        if self._briefing is not None:
            current = list(self._briefing.get("warnings", []))
            current.append(f"Refresh failed: {message}")
            self._briefing = {**self._briefing, "warnings": current}
            self._render(self._briefing)
        else:
            self._show_error(message)

    def _on_finished(self) -> None:
        worker = self._worker
        self._worker = None
        self.refresh_button.setEnabled(True)
        self.refresh_button.setText("Refresh")
        self.progress.setVisible(False)
        if worker is not None:
            worker.deleteLater()

    def _manual_refresh(self) -> None:
        if not self.service.get_config().get("enabled", False):
            self._show_disabled()
            return
        self._start_refresh(force=True, allow_network=True)

    def handle_background_briefing(self, briefing: dict) -> None:
        """Accept a briefing generated by the daily scheduler."""
        if not isinstance(briefing, dict):
            return
        if self._worker is not None and self._worker.isRunning():
            return
        if self.service.get_config().get("enabled", False):
            self._render(briefing)

    # ------------------------------------------------------------------
    # Topics
    # ------------------------------------------------------------------

    def _refresh_topic_chips(self) -> None:
        while self.topic_layout.count():
            item = self.topic_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._topic_buttons = {}
        self._topic_order = list(TOPICS)
        preferred = set(self.service.get_config().get("preferred_topics", []))
        for topic in self._topic_order:
            button = QPushButton(_button_text(topic))
            button.setObjectName("intelChip")
            button.setCheckable(True)
            button.setChecked(topic in preferred)
            button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.clicked.connect(lambda checked, name=topic: self._on_topic_toggled(name, checked))
            self._topic_buttons[topic] = button
            self.topic_layout.addWidget(button)
        self._relayout_topics()

    def _relayout_topics(self) -> None:
        """Reflow compact topic pills for the current width."""
        layout = getattr(self, "topic_layout", None)
        if layout is None:
            return
        layout.invalidate()
        container = getattr(self, "topic_container", None)
        if container is not None:
            container.updateGeometry()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._relayout_topics()

    def _on_topic_toggled(self, topic: str, checked: bool) -> None:
        config = self.service.get_config()
        topics = set(config.get("preferred_topics", []))
        if checked:
            topics.add(topic)
        else:
            topics.discard(topic)
        self.service.set_preferred_topics(topics)
        self._topic_timer.start()

    def _rebuild_after_topic_change(self) -> None:
        if not self.service.get_config().get("enabled", False):
            return
        if self._briefing is not None:
            self._start_refresh(force=True, allow_network=False)
        else:
            self._start_refresh(force=False, allow_network=True)

    def _toggle_saved(self) -> None:
        self._saved_only = bool(self.saved_button.isChecked())
        if self._briefing is not None:
            self._render(self._briefing)

    # ------------------------------------------------------------------
    # Feedback and preferences
    # ------------------------------------------------------------------

    def _on_feedback(self, article_id: str, action: str, topic: str) -> None:
        try:
            self.service.record_feedback(article_id, action, topic=topic or None)
        except Exception as exc:  # noqa: BLE001 - feedback is never worth a crash
            self.warning_label.setText(f"Could not save feedback: {exc}")
            self.warning_label.setVisible(True)
            return

        if action == "topic_not_interested" and topic:
            config = self.service.get_config()
            topics = [item for item in config.get("preferred_topics", []) if item != topic]
            if len(topics) != len(config.get("preferred_topics", [])):
                self.service.set_preferred_topics(topics)
                self._refresh_topic_chips()
        if self._briefing is not None:
            self._render(self._briefing)

    def _open_preferences(self) -> None:
        """Navigate to Settings → News instead of opening a modal dialog."""
        self.news_settings_requested.emit()

    def on_preferences_applied(self) -> None:
        """React to a save in the News settings tab."""
        self._refresh_topic_chips()
        if not self.service.get_config().get("enabled", False):
            self._show_disabled()
            self.enabled_changed.emit(False)
            return
        self.enabled_changed.emit(True)
        self._start_refresh(force=True, allow_network=True)

    def _on_add_quest(self, title: str) -> None:
        """Add an article as a quest, only after explicit confirmation."""
        if not isinstance(title, str) or not title.strip():
            return
        answer = QMessageBox.question(
            self,
            "Add Quest",
            f"Add this article as an active quest?\n\n{title.strip()}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        from system_sl.core.tasks import add_tasks

        try:
            add_tasks("general", title.strip())
        except ValueError:
            show_toast(self, "A quest with this title already exists.", level="info", title="Add Quest")
            return
        except Exception as exc:  # noqa: BLE001 - a quest failure must not crash Intel
            show_toast(self, f"The quest could not be added: {exc}", level="warning", title="Add Quest")
            return
        show_toast(
            self,
            "Quest added. It will influence tomorrow's briefing.",
            level="success",
            title="Add Quest",
        )

    def _enable_daily_intel(self) -> None:
        self.service.set_enabled(True)
        self.enabled_changed.emit(True)
        self._refresh_topic_chips()
        self._start_refresh(force=False, allow_network=True)

    def shutdown(self, wait_ms: int = 250) -> None:
        """Give a running refresh a brief chance to finish before the window goes away."""
        self._topic_timer.stop()
        worker = self._worker
        if worker is None:
            return
        if worker.isRunning():
            worker.requestInterruption()
            # It is a daemon thread: if a request is still in flight, the
            # process can exit without Qt aborting on a running QThread.
            worker.wait(wait_ms)
        else:
            worker.wait(0)

    def closeEvent(self, event):
        # Workers are daemon threads, so closing the window can let an
        # in-flight request finish in the background. Application shutdown
        # asks for a longer grace period.
        self.shutdown(wait_ms=250)
        super().closeEvent(event)

    def refresh_theme(self, tokens: dict | None = None) -> None:
        self._tokens = tokens or get_current_theme_tokens()
        self.update()
