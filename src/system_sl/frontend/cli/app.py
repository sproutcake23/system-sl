"""Interactive CLI application loop for System-SL."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import questionary
from goal_engine import Goal, GoalStatus, MatchOutcome, evaluate_goal, is_snoozed
from priority_engine import as_datetime
from rich.console import Console

from system_sl.core.goals import (
    add_goal,
    get_due_reminders,
    get_low_energy_since,
    is_low_energy_active,
    load_goal_settings,
    load_goals,
    load_priority_settings,
    remove_goal,
    set_low_energy,
    snooze_goal,
    update_goal,
)
from system_sl.core.priority_engine_new import run_prioritization
from system_sl.core.tasks import (
    confirm_task_goal,
    create_task_with_goal_match,
    load_all_goal_tasks,
    mark_task_completed,
    remove_tasks,
    set_task_goal,
)
from system_sl.frontend.cli.views import (
    render_dashboard,
    render_goals_table,
    render_reminders_panel,
)


def _validate_deadline(text: str) -> bool | str:
    stripped = text.strip()
    if not stripped:
        return True
    try:
        as_datetime(stripped, end_of_day=True)
        return True
    except Exception:
        return "Enter YYYY-MM-DD (or YYYY-MM-DD HH:MM), or leave blank"


class _QuestionaryPrompter:
    """Thin wrapper over questionary so tests can inject deterministic answers."""

    def select(self, message: str, choices: list[Any]):
        return questionary.select(message, choices=choices).ask()

    def text(self, message: str, *, validate=None) -> str | None:
        return questionary.text(message, validate=validate).ask()

    def confirm(self, message: str, *, default: bool = True) -> bool | None:
        return questionary.confirm(message, default=default).ask()


class SystemCLI:
    """Interactive terminal workflow backed by ``goal_engine`` and ``priority_engine``."""

    def __init__(
        self,
        *,
        console: Console | None = None,
        prompter=None,
        embedder=None,
    ) -> None:
        self.console = console or Console()
        self.prompter = prompter or _QuestionaryPrompter()
        self.embedder = embedder

    def handle_startup_reminders(self, *, today: date | None = None) -> None:
        """Show due STALLED / EMPTY reminders once and let the user dismiss or snooze."""
        current_day = today or date.today()
        reminders = get_due_reminders(today=current_day, mark_reminded=True)
        if not reminders:
            return

        render_reminders_panel(self.console, reminders)

        choices = [questionary.Choice("Dismiss reminders", value="dismiss")]
        for goal, status in reminders:
            choices.append(
                questionary.Choice(
                    f"Snooze '{goal.text}' ({status.state.value})",
                    value=goal.id,
                )
            )
        choice = self.prompter.select("Reminders:", choices)
        if choice and choice != "dismiss":
            days_choice = self.prompter.select(
                "Snooze for how long?",
                [
                    questionary.Choice("3 days", value=3),
                    questionary.Choice("7 days", value=7),
                    questionary.Choice("14 days", value=14),
                    questionary.Choice("Cancel", value=None),
                ],
            )
            if days_choice:
                snoozed = snooze_goal(choice, days_choice, today=current_day)
                self.console.print(
                    f"[yellow]Snoozed '{snoozed.text}' until {snoozed.snooze_until}.[/yellow]"
                )

    def add_task_flow(self) -> None:
        """Minimal-friction task creation: title + cognitive_weight + optional deadline."""
        title = self.prompter.text(
            "Task title:",
            validate=lambda val: True if val.strip() else "Title is required",
        )
        if not title or not title.strip():
            return

        weight = self.prompter.select(
            "Cognitive weight:",
            [
                questionary.Choice("Light (quick / low focus)", value="light"),
                questionary.Choice("Medium (standard work)", value="medium"),
                questionary.Choice("Heavy (deep focus)", value="heavy"),
            ],
        )
        if weight is None:
            return

        raw_deadline = self.prompter.text(
            "Deadline (YYYY-MM-DD, optional — Enter to skip):",
            validate=_validate_deadline,
        )
        if raw_deadline is None:
            return
        deadline = raw_deadline.strip() or None

        try:
            saved, match = create_task_with_goal_match(
                title.strip(),
                weight,
                deadline=deadline,
                embedder=self.embedder,
            )
        except ValueError as exc:
            self.console.print(f"[red]{exc}[/red]")
            return

        goals_by_id = {g.id: g for g in load_goals()}
        if match.outcome is MatchOutcome.AUTO and match.goal_id in goals_by_id:
            goal = goals_by_id[match.goal_id]
            self.console.print(
                f"[green]✓ Added '{saved['title']}'[/green] "
                f"[cyan](auto-linked to goal: {goal.text})[/cyan]"
            )
        elif match.outcome is MatchOutcome.SUGGEST and match.goal_id in goals_by_id:
            goal = goals_by_id[match.goal_id]
            self.console.print(f"[green]✓ Added '{saved['title']}'[/green]")
            confirm = self.prompter.confirm(
                f"Link to goal '{goal.text}'?",
                default=True,
            )
            if confirm:
                confirm_task_goal(saved["id"], match)
                self.console.print(f"[cyan]✓ Linked to goal: {goal.text}[/cyan]")
        else:
            self.console.print(f"[green]✓ Added '{saved['title']}'[/green]")

        try:
            from system_sl.chatbot.config import load_config

            cfg = load_config()
        except Exception:
            cfg = None
        if cfg is not None and getattr(cfg, "task_enrichment_enabled", False):
            from system_sl.chatbot.task_enrichment import enrich_task_description

            goal_text = (
                goals_by_id[match.goal_id].text
                if match.goal_id and match.goal_id in goals_by_id
                else ""
            )
            with self.console.status("Writing AI task description…"):
                outcome = enrich_task_description(
                    saved["id"],
                    saved["title"],
                    goal_text=goal_text,
                    config=cfg,
                )
            if outcome.status == "enriched":
                note = " with web sources" if outcome.sources else ""
                self.console.print(f"[cyan]✓ AI description added{note}[/cyan]")

    def complete_task_flow(self, ranked: list[dict]) -> None:
        if not ranked:
            self.console.print("[dim]No pending tasks to complete.[/dim]")
            return

        choices = [
            questionary.Choice(
                f"#{t['rank']} [{t['quadrant']}] {t['title']}",
                value=t["id"],
            )
            for t in ranked
        ]
        choices.append(questionary.Choice("Cancel", value=None))
        task_id = self.prompter.select("Select task to mark complete:", choices)
        if not task_id:
            return
        title = mark_task_completed(task_id=task_id)
        self.console.print(f"[green]✓ Completed '{title}'[/green]")

    def task_actions_flow(self, ranked: list[dict]) -> None:
        if not ranked:
            self.console.print("[dim]No pending tasks available.[/dim]")
            return

        choices = [
            questionary.Choice(
                f"#{t['rank']} [{t['quadrant']}] {t['title']}",
                value=t,
            )
            for t in ranked
        ]
        choices.append(questionary.Choice("Back", value=None))
        selected = self.prompter.select("Choose a task:", choices)
        if not selected:
            return

        action = self.prompter.select(
            f"Action for '{selected['title']}':",
            [
                questionary.Choice("Link / change goal", value="link"),
                questionary.Choice("Delete task", value="delete"),
                questionary.Choice("Back", value=None),
            ],
        )
        if action == "link":
            goals = load_goals()
            goal_choices = [questionary.Choice("No goal (unlink)", value=None)]
            goal_choices.extend(
                questionary.Choice(f"{g.text} (impact {g.impact}/5)", value=g.id)
                for g in goals
            )
            goal_choices.append(questionary.Choice("Cancel", value="__cancel__"))
            picked = self.prompter.select("Assign goal:", goal_choices)
            if picked == "__cancel__":
                return
            set_task_goal(selected["id"], picked)
            self.console.print("[cyan]✓ Updated task goal link.[/cyan]")
        elif action == "delete":
            if self.prompter.confirm(
                f"Delete task '{selected['title']}'?",
                default=False,
            ):
                removed = remove_tasks(task_id=selected["id"])
                self.console.print(f"[yellow]Deleted '{removed}'.[/yellow]")

    def goals_manager_flow(self) -> None:
        while True:
            goals = load_goals()
            settings = load_goal_settings()
            all_tasks = load_all_goal_tasks()
            today = date.today()
            rows: list[tuple[Goal, GoalStatus]] = [
                (g, evaluate_goal(g, all_tasks, today, settings)) for g in goals
            ]
            render_goals_table(self.console, rows, today=today)

            action = self.prompter.select(
                "Goals Manager:",
                [
                    questionary.Choice("Add goal", value="add"),
                    questionary.Choice("Edit goal impact", value="impact"),
                    questionary.Choice("Snooze / unsnooze goal", value="snooze"),
                    questionary.Choice("Delete goal", value="delete"),
                    questionary.Choice("Back to dashboard", value="back"),
                ],
            )
            if action in (None, "back"):
                return
            if action == "add":
                text = self.prompter.text(
                    "Atomic goal (e.g. 'Learn Docker'):",
                    validate=lambda v: True if v.strip() else "Goal text is required",
                )
                if not text or not text.strip():
                    continue
                impact = self.prompter.select(
                    "Impact level (1-5):",
                    [
                        questionary.Choice("5 — Core / highest impact", value=5),
                        questionary.Choice("4 — High impact", value=4),
                        questionary.Choice("3 — Medium impact", value=3),
                        questionary.Choice("2 — Supporting", value=2),
                        questionary.Choice("1 — Low impact", value=1),
                    ],
                )
                if impact is None:
                    continue
                created = add_goal(text.strip(), impact, embedder=self.embedder)
                self.console.print(
                    f"[green]✓ Added goal '{created.text}' (impact {created.impact}/5)[/green]"
                )
            elif action == "impact":
                if not goals:
                    self.console.print("[dim]No goals to edit.[/dim]")
                    continue
                goal_id = self.prompter.select(
                    "Select goal:",
                    [
                        questionary.Choice(f"{g.text} (impact {g.impact}/5)", value=g.id)
                        for g in goals
                    ]
                    + [questionary.Choice("Cancel", value=None)],
                )
                if not goal_id:
                    continue
                impact = self.prompter.select(
                    "New impact (1-5):",
                    [questionary.Choice(str(level), value=level) for level in (5, 4, 3, 2, 1)],
                )
                if impact is None:
                    continue
                updated = update_goal(goal_id, impact=impact)
                self.console.print(
                    f"[green]✓ Updated '{updated.text}' impact to {updated.impact}/5[/green]"
                )
            elif action == "snooze":
                if not goals:
                    self.console.print("[dim]No goals to snooze.[/dim]")
                    continue
                goal_id = self.prompter.select(
                    "Select goal:",
                    [
                        questionary.Choice(
                            f"{g.text}{' (snoozed)' if is_snoozed(g, today) else ''}",
                            value=g.id,
                        )
                        for g in goals
                    ]
                    + [questionary.Choice("Cancel", value=None)],
                )
                if not goal_id:
                    continue
                duration = self.prompter.select(
                    "Snooze duration:",
                    [
                        questionary.Choice("3 days", value=3),
                        questionary.Choice("7 days", value=7),
                        questionary.Choice("14 days", value=14),
                        questionary.Choice("Clear snooze", value=0),
                        questionary.Choice("Cancel", value=None),
                    ],
                )
                if duration is None:
                    continue
                if duration == 0:
                    cleared = update_goal(goal_id, clear_snooze=True)
                    self.console.print(f"[cyan]Cleared snooze for '{cleared.text}'.[/cyan]")
                else:
                    snoozed = snooze_goal(goal_id, duration, today=today)
                    self.console.print(
                        f"[yellow]Snoozed '{snoozed.text}' until {snoozed.snooze_until}.[/yellow]"
                    )
            elif action == "delete":
                if not goals:
                    self.console.print("[dim]No goals to delete.[/dim]")
                    continue
                goal_id = self.prompter.select(
                    "Select goal to delete:",
                    [questionary.Choice(g.text, value=g.id) for g in goals]
                    + [questionary.Choice("Cancel", value=None)],
                )
                if not goal_id:
                    continue
                if self.prompter.confirm("Delete this goal? Linked tasks will be unlinked.", default=False):
                    removed = remove_goal(goal_id)
                    self.console.print(f"[yellow]Deleted goal '{removed.text}'.[/yellow]")

    def toggle_low_energy_flow(self) -> None:
        now = datetime.now()
        active = is_low_energy_active(now=now)
        set_low_energy(not active, now=now)
        if not active:
            hours = load_priority_settings().low_energy_hours
            self.console.print(
                f"[cyan]Low-Energy Mode ON ({hours:g}h window) — prioritizing lighter tasks.[/cyan]"
            )
        else:
            self.console.print("[green]Low-Energy Mode OFF — full cognitive strength restored.[/green]")

    def run_once(self) -> str | None:
        """Render the ranked dashboard once and execute one chosen action."""
        now = datetime.now()
        ranking = run_prioritization(display=False, now=now)
        p_settings = load_priority_settings()
        goals = load_goals()
        render_dashboard(
            self.console,
            ranking,
            low_energy_since=get_low_energy_since(),
            low_energy_hours=p_settings.low_energy_hours,
            goal_count=len(goals),
            now=now,
        )

        low_active = bool(ranking.get("low_energy", False))
        toggle_label = (
            "Toggle Low-Energy Mode (currently ON -> turn OFF)"
            if low_active
            else "Toggle Low-Energy Mode (currently OFF -> turn ON)"
        )
        action = self.prompter.select(
            "Choose action:",
            [
                questionary.Choice("Add Task", value="add_task"),
                questionary.Choice("Complete Task", value="complete_task"),
                questionary.Choice("Task Actions (Link Goal / Delete)", value="task_actions"),
                questionary.Choice(f"Manage Goals ({len(goals)})", value="goals"),
                questionary.Choice(toggle_label, value="toggle_energy"),
                questionary.Choice("Refresh / Re-rank", value="refresh"),
                questionary.Choice("Exit", value="exit"),
            ],
        )
        if action in (None, "exit"):
            return "exit"

        ranked = ranking.get("all_tasks_ranked") or []
        if action == "add_task":
            self.add_task_flow()
        elif action == "complete_task":
            self.complete_task_flow(ranked)
        elif action == "task_actions":
            self.task_actions_flow(ranked)
        elif action == "goals":
            self.goals_manager_flow()
        elif action == "toggle_energy":
            self.toggle_low_energy_flow()
        return action

    def run(self) -> int:
        """Launch the interactive CLI session."""
        self.handle_startup_reminders()
        while True:
            try:
                outcome = self.run_once()
            except KeyboardInterrupt:
                self.console.print("\n[dim]Exiting System-SL CLI.[/dim]")
                return 0
            if outcome == "exit":
                self.console.print("[dim]Session ended.[/dim]")
                return 0


def main() -> int:
    """Entrypoint for ``system-sl --cli`` and ``system-sl-cli``."""
    return SystemCLI().run()
