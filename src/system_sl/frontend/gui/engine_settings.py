"""GUI editor for ``goal_settings.json``, ``priority_settings.json``, and matrix layout."""

from __future__ import annotations

from goal_engine import Settings as GoalSettings
from priority_engine import PrioritySettings
from PySide6.QtCore import QSettings, Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from system_sl.core.goals import (
    load_goal_settings,
    load_priority_settings,
    save_goal_settings,
    save_priority_settings,
)
from system_sl.frontend.gui.icons import get_icon
from system_sl.frontend.gui.theme import get_current_theme_tokens


def _make_double_spin(
    minimum: float,
    maximum: float,
    step: float,
    decimals: int = 3,
    tooltip: str = "",
) -> QDoubleSpinBox:
    spin = QDoubleSpinBox()
    spin.setRange(minimum, maximum)
    spin.setSingleStep(step)
    spin.setDecimals(decimals)
    if tooltip:
        spin.setToolTip(tooltip)
    return spin


def _make_int_spin(
    minimum: int,
    maximum: int,
    tooltip: str = "",
) -> QSpinBox:
    spin = QSpinBox()
    spin.setRange(minimum, maximum)
    if tooltip:
        spin.setToolTip(tooltip)
    return spin


class EngineSettingsPage(QWidget):
    """Settings tab exposing all Goal Engine and Priority Engine parameters."""

    saved = Signal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        intro = QLabel(
            "Configure goal matching thresholds, neglect reminder windows, "
            "priority scoring curves, context weights, and energy fit."
        )
        intro.setWordWrap(True)
        root.addWidget(intro)
        self._intro = intro

        # --- Goal Engine ---
        goal_box = QGroupBox("Goal Engine (goal_settings.json)")
        goal_form = QFormLayout(goal_box)

        self.plan_window_spin = _make_int_spin(
            1, 365, "Days with no task planned for a goal before it becomes EMPTY."
        )
        self.progress_window_spin = _make_int_spin(
            1, 365, "Days with no task completed before a goal becomes STALLED / EMPTY."
        )
        self.t_low_spin = _make_double_spin(
            0.0, 0.999, 0.01, 3, "Best cosine below this assigns no goal."
        )
        self.t_high_spin = _make_double_spin(
            0.001, 1.0, 0.01, 3, "Best cosine at or above this auto-links the goal."
        )
        self.t_ref_spin = _make_double_spin(
            0.001, 1.0, 0.01, 3, "Cosine that rescales to full relevance (1.0)."
        )
        self.model_name_label = QLabel("")
        self.model_name_label.setTextFormat(Qt.PlainText)

        goal_form.addRow("Plan window (days):", self.plan_window_spin)
        goal_form.addRow("Progress window (days):", self.progress_window_spin)
        goal_form.addRow("Suggest threshold (t_low):", self.t_low_spin)
        goal_form.addRow("Auto-link threshold (t_high):", self.t_high_spin)
        goal_form.addRow("Strong-match reference (t_ref):", self.t_ref_spin)
        goal_form.addRow("Embedding model:", self.model_name_label)
        root.addWidget(goal_box)

        # --- Priority Engine: Urgency & Importance ---
        scoring_box = QGroupBox("Priority Scoring (priority_settings.json)")
        scoring_form = QFormLayout(scoring_box)

        self.tau_spin = _make_double_spin(
            0.1, 365.0, 0.5, 2, "Urgency decay constant (days) for dated tasks."
        )
        self.overdue_half_life_spin = _make_double_spin(
            0.5, 365.0, 1.0, 1, "Decay half-life (days) for overdue urgency."
        )
        self.overdue_floor_spin = _make_double_spin(
            0.0, 1.0, 0.05, 3, "Lower urgency floor for very stale overdue tasks."
        )
        self.undated_urgency_spin = _make_double_spin(
            0.0, 1.0, 0.01, 3, "Base urgency for undated tasks."
        )
        self.undated_cap_spin = _make_double_spin(
            0.0, 1.0, 0.01, 3, "Maximum urgency for stalled-boosted tasks."
        )
        self.stalled_boost_spin = _make_double_spin(
            0.0, 1.0, 0.01, 3, "Max urgency boost at impact 5 (scaled by impact / 5)."
        )
        self.stalled_max_per_goal_spin = _make_int_spin(
            0, 50, "Max promoted STALLED tasks per stalled goal."
        )
        self.stalled_max_total_spin = _make_int_spin(
            0, 100, "Max promoted STALLED tasks overall."
        )
        self.imminent_hours_spin = _make_double_spin(
            0.5, 720.0, 1.0, 1, "Deadline tier window (hours)."
        )
        self.baseline_imp_spin = _make_double_spin(
            0.0, 1.0, 0.01, 3, "Floor importance for unlinked / weakly linked tasks."
        )
        self.important_thresh_spin = _make_double_spin(
            0.0, 1.0, 0.01, 3, "Quadrant cutoff between Important (Q1/Q2) and not (Q3/Q4)."
        )
        self.urgent_thresh_spin = _make_double_spin(
            0.0, 1.0, 0.01, 3, "Quadrant cutoff between Urgent (Q1/Q3) and not (Q2/Q4)."
        )

        scoring_form.addRow("Urgency decay tau (days):", self.tau_spin)
        scoring_form.addRow("Overdue decay half-life (days):", self.overdue_half_life_spin)
        scoring_form.addRow("Overdue urgency floor:", self.overdue_floor_spin)
        scoring_form.addRow("Undated base urgency:", self.undated_urgency_spin)
        scoring_form.addRow("Undated urgency cap:", self.undated_cap_spin)
        scoring_form.addRow("Stalled goal boost (max @5):", self.stalled_boost_spin)
        scoring_form.addRow("Stalled cap per goal:", self.stalled_max_per_goal_spin)
        scoring_form.addRow("Stalled cap total:", self.stalled_max_total_spin)
        scoring_form.addRow("Imminent window (hours):", self.imminent_hours_spin)
        scoring_form.addRow("Baseline importance:", self.baseline_imp_spin)
        scoring_form.addRow("Important quadrant threshold:", self.important_thresh_spin)
        scoring_form.addRow("Urgent quadrant threshold:", self.urgent_thresh_spin)
        root.addWidget(scoring_box)

        # --- Context Weights & Detection ---
        ctx_box = QGroupBox("Context Modes (Growth / Pressure / Recovery)")
        ctx_form = QFormLayout(ctx_box)

        self.growth_wi_spin = _make_double_spin(
            0.01, 0.99, 0.05, 3, "Importance weight in GROWTH context."
        )
        self.pressure_wi_spin = _make_double_spin(
            0.01, 0.99, 0.05, 3, "Importance weight in PRESSURE context."
        )
        self.recovery_wi_spin = _make_double_spin(
            0.01, 0.99, 0.05, 3, "Importance weight in RECOVERY context."
        )
        self.pressure_min_due_spin = _make_int_spin(
            1, 100, "Tasks due within the imminent window to trigger PRESSURE."
        )
        self.recovery_min_overdue_spin = _make_int_spin(
            1, 100, "Overdue tasks needed to trigger RECOVERY."
        )
        self.recovery_min_pending_spin = _make_int_spin(
            0, 500, "Pending task count threshold for idle-backlog RECOVERY."
        )
        self.recovery_idle_days_spin = _make_int_spin(
            1, 90, "Days without completions for idle-backlog RECOVERY."
        )

        ctx_form.addRow("Growth importance weight:", self.growth_wi_spin)
        ctx_form.addRow("Pressure importance weight:", self.pressure_wi_spin)
        ctx_form.addRow("Recovery importance weight:", self.recovery_wi_spin)
        ctx_form.addRow("Pressure min due soon:", self.pressure_min_due_spin)
        ctx_form.addRow("Recovery min overdue:", self.recovery_min_overdue_spin)
        ctx_form.addRow("Recovery min pending:", self.recovery_min_pending_spin)
        ctx_form.addRow("Recovery idle days:", self.recovery_idle_days_spin)
        root.addWidget(ctx_box)

        # --- Energy Fit & Matrix Display ---
        energy_box = QGroupBox("Energy Fit & Matrix Display")
        energy_form = QFormLayout(energy_box)

        self.strength_normal_spin = _make_double_spin(
            0.5, 10.0, 0.25, 2, "Task load capacity in normal energy mode."
        )
        self.strength_low_spin = _make_double_spin(
            0.5, 10.0, 0.25, 2, "Task load capacity when Low-Energy mode is ON."
        )
        self.fit_penalty_spin = _make_double_spin(
            0.0, 2.0, 0.05, 3, "Score penalty per unit of load above strength."
        )
        self.fit_floor_spin = _make_double_spin(
            0.01, 1.0, 0.05, 3, "Minimum energy fit multiplier."
        )
        self.low_energy_hours_spin = _make_double_spin(
            0.5, 24.0, 0.5, 1, "Hours before Low-Energy mode turns itself off."
        )
        self.matrix_style_combo = QComboBox()
        self.matrix_style_combo.addItem("Side by side", "side_by_side")
        self.matrix_style_combo.addItem("Top / below (Q1 + Q4)", "top_below")

        energy_form.addRow("Normal strength:", self.strength_normal_spin)
        energy_form.addRow("Low-energy strength:", self.strength_low_spin)
        energy_form.addRow("Fit penalty per unit:", self.fit_penalty_spin)
        energy_form.addRow("Fit floor:", self.fit_floor_spin)
        energy_form.addRow("Low-energy duration (hours):", self.low_energy_hours_spin)
        energy_form.addRow("Two-quadrant matrix layout:", self.matrix_style_combo)
        root.addWidget(energy_box)

        # --- Actions & Status ---
        btn_row = QHBoxLayout()
        self.save_button = QPushButton("Save Settings")
        self.save_button.setIcon(get_icon("save"))
        self.save_button.clicked.connect(self._on_save)

        self.reset_button = QPushButton("Reset to Defaults")
        self.reset_button.setIcon(get_icon("refresh"))
        self.reset_button.clicked.connect(self._on_reset_defaults)

        btn_row.addWidget(self.save_button)
        btn_row.addWidget(self.reset_button)
        btn_row.addStretch(1)
        root.addLayout(btn_row)

        self.status_label = QLabel("")
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)
        root.addStretch(1)

        self.refresh_theme()
        self.reload()

    def refresh_theme(self, tokens: dict | None = None) -> None:
        tokens = tokens or get_current_theme_tokens()
        muted = tokens.get("sys_color_text_secondary", "#9fb3c8")
        self._intro.setStyleSheet(f"color: {muted}; font-size: 12px;")

    def _apply_goal_settings(self, gs: GoalSettings) -> None:
        self.plan_window_spin.setValue(gs.plan_window_days)
        self.progress_window_spin.setValue(gs.progress_window_days)
        self.t_low_spin.setValue(gs.t_low)
        self.t_high_spin.setValue(gs.t_high)
        self.t_ref_spin.setValue(gs.t_ref)
        self.model_name_label.setText(gs.model_name)

    def _apply_priority_settings(self, ps: PrioritySettings) -> None:
        self.tau_spin.setValue(ps.urgency_tau_days)
        self.overdue_half_life_spin.setValue(ps.overdue_half_life_days)
        self.overdue_floor_spin.setValue(ps.overdue_urgency_floor)
        self.undated_urgency_spin.setValue(ps.undated_urgency)
        self.undated_cap_spin.setValue(ps.undated_urgency_cap)
        self.stalled_boost_spin.setValue(ps.stalled_goal_boost)
        self.stalled_max_per_goal_spin.setValue(ps.stalled_max_per_goal)
        self.stalled_max_total_spin.setValue(ps.stalled_max_total)
        self.imminent_hours_spin.setValue(ps.imminent_window_hours)
        self.baseline_imp_spin.setValue(ps.baseline_importance)
        self.important_thresh_spin.setValue(ps.important_threshold)
        self.urgent_thresh_spin.setValue(ps.urgent_threshold)
        self.growth_wi_spin.setValue(ps.growth_importance_weight)
        self.pressure_wi_spin.setValue(ps.pressure_importance_weight)
        self.recovery_wi_spin.setValue(ps.recovery_importance_weight)
        self.pressure_min_due_spin.setValue(ps.pressure_min_due_soon)
        self.recovery_min_overdue_spin.setValue(ps.recovery_min_overdue)
        self.recovery_min_pending_spin.setValue(ps.recovery_min_pending)
        self.recovery_idle_days_spin.setValue(ps.recovery_idle_days)
        self.strength_normal_spin.setValue(ps.strength_normal)
        self.strength_low_spin.setValue(ps.strength_low)
        self.fit_penalty_spin.setValue(ps.fit_penalty_per_unit)
        self.fit_floor_spin.setValue(ps.fit_floor)
        self.low_energy_hours_spin.setValue(ps.low_energy_hours)

    def reload(self) -> None:
        self._apply_goal_settings(load_goal_settings())
        self._apply_priority_settings(load_priority_settings())
        style = QSettings("system-sl", "AppConfig").value(
            "matrix_layout_style", "side_by_side", type=str
        )
        idx = self.matrix_style_combo.findData(style)
        self.matrix_style_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.status_label.setText("")

    def _on_reset_defaults(self) -> None:
        self._apply_goal_settings(GoalSettings())
        self._apply_priority_settings(PrioritySettings())
        self.matrix_style_combo.setCurrentIndex(0)
        self.status_label.setText("Loaded defaults — click Save Settings to apply.")

    def _build_goal_settings(self) -> GoalSettings:
        current = load_goal_settings()
        return GoalSettings(
            plan_window_days=self.plan_window_spin.value(),
            progress_window_days=self.progress_window_spin.value(),
            t_low=round(self.t_low_spin.value(), 4),
            t_high=round(self.t_high_spin.value(), 4),
            t_ref=round(self.t_ref_spin.value(), 4),
            model_name=current.model_name,
        )

    def _build_priority_settings(self) -> PrioritySettings:
        return PrioritySettings(
            urgency_tau_days=round(self.tau_spin.value(), 4),
            overdue_half_life_days=round(self.overdue_half_life_spin.value(), 4),
            overdue_urgency_floor=round(self.overdue_floor_spin.value(), 4),
            undated_urgency=round(self.undated_urgency_spin.value(), 4),
            undated_urgency_cap=round(self.undated_cap_spin.value(), 4),
            stalled_goal_boost=round(self.stalled_boost_spin.value(), 4),
            stalled_max_per_goal=self.stalled_max_per_goal_spin.value(),
            stalled_max_total=self.stalled_max_total_spin.value(),
            imminent_window_hours=round(self.imminent_hours_spin.value(), 4),
            baseline_importance=round(self.baseline_imp_spin.value(), 4),
            growth_importance_weight=round(self.growth_wi_spin.value(), 4),
            pressure_importance_weight=round(self.pressure_wi_spin.value(), 4),
            recovery_importance_weight=round(self.recovery_wi_spin.value(), 4),
            pressure_min_due_soon=self.pressure_min_due_spin.value(),
            recovery_min_overdue=self.recovery_min_overdue_spin.value(),
            recovery_min_pending=self.recovery_min_pending_spin.value(),
            recovery_idle_days=self.recovery_idle_days_spin.value(),
            strength_normal=round(self.strength_normal_spin.value(), 4),
            strength_low=round(self.strength_low_spin.value(), 4),
            fit_penalty_per_unit=round(self.fit_penalty_spin.value(), 4),
            fit_floor=round(self.fit_floor_spin.value(), 4),
            low_energy_hours=round(self.low_energy_hours_spin.value(), 4),
            important_threshold=round(self.important_thresh_spin.value(), 4),
            urgent_threshold=round(self.urgent_thresh_spin.value(), 4),
        )

    def _on_save(self) -> None:
        try:
            gs = self._build_goal_settings()
            ps = self._build_priority_settings()
            save_goal_settings(gs)
            save_priority_settings(ps)
            style = self.matrix_style_combo.currentData() or "side_by_side"
            QSettings("system-sl", "AppConfig").setValue("matrix_layout_style", style)
        except (ValueError, OSError) as exc:
            self.status_label.setText(f"Could not save settings: {exc}")
            return

        self.status_label.setText("Saved Goals & Priority settings.")
        self.saved.emit()
