"""Rich rendering helpers for the System-SL CLI."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from goal_engine import Goal, GoalState, GoalStatus, is_snoozed
from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

_CONTEXT_STYLE = {
    "growth": ("GROWTH", "bold green"),
    "pressure": ("PRESSURE", "bold red"),
    "recovery": ("RECOVERY", "bold magenta"),
}

_QUADRANT_STYLE = {
    "Q1": ("Q1 ⚡", "bold red"),
    "Q2": ("Q2 📅", "bold cyan"),
    "Q3": ("Q3 ⏩", "bold yellow"),
    "Q4": ("Q4 🗑", "dim white"),
}

_WEIGHT_STYLE = {
    "light": ("light", "green"),
    "medium": ("medium", "yellow"),
    "heavy": ("heavy", "red"),
}

_GOAL_STATE_STYLE = {
    GoalState.ON_TRACK: ("ON TRACK", "green"),
    GoalState.STALLED: ("STALLED", "bold yellow"),
    GoalState.EMPTY: ("EMPTY", "bold red"),
}


def format_low_energy_status(
    low_energy: bool,
    since: datetime | None,
    low_energy_hours: float,
    now: datetime,
) -> Text:
    """Format the Low-Energy status badge with remaining duration when active."""
    if not low_energy or since is None:
        return Text("Low Energy: OFF (Strength 3.0)", style="dim")

    expires_at = since + timedelta(hours=low_energy_hours)
    remaining = max(timedelta(0), expires_at - now)
    total_mins = int(remaining.total_seconds() // 60)
    hours, mins = divmod(total_mins, 60)
    return Text(
        f"Low Energy: ON (Strength 1.5 · {hours}h {mins:02d}m left)",
        style="bold cyan",
    )


def render_reminders_panel(
    console: Console,
    reminders: list[tuple[Goal, GoalStatus]],
) -> None:
    """Render due STALLED / EMPTY goal neglect reminders in a Rich panel."""
    if not reminders:
        return

    lines: list[Text] = []
    for goal, status in reminders:
        label, style = _GOAL_STATE_STYLE.get(
            status.state, (status.state.value.upper(), "yellow")
        )
        line = Text()
        line.append(f"[{label}] ", style=style)
        line.append(status.message, style="white")
        line.append(f"  (impact {goal.impact}/5)", style="dim")
        lines.append(line)

    body = Text("\n").join(lines)
    console.print(
        Panel(
            body,
            title="[bold yellow]Goal Reminders[/bold yellow]",
            border_style="yellow",
            padding=(0, 1),
        )
    )


def render_dashboard(
    console: Console,
    ranking: dict,
    *,
    low_energy_since: datetime | None = None,
    low_energy_hours: float = 4.0,
    goal_count: int = 0,
    now: datetime | None = None,
) -> None:
    """Render the header status bar and ranked task table."""
    current_now = now or datetime.now()
    ctx_key = str(ranking.get("context") or "growth").lower()
    ctx_label, ctx_style = _CONTEXT_STYLE.get(
        ctx_key, (ctx_key.upper(), "bold white")
    )
    w_i = int(round(float(ranking.get("importance_weight", 0.6)) * 100))
    w_u = int(round(float(ranking.get("urgency_weight", 0.4)) * 100))
    low_energy = bool(ranking.get("low_energy", False))

    header = Text()
    header.append("Context: ", style="bold")
    header.append(ctx_label, style=ctx_style)
    header.append(f" (Importance {w_i}% · Urgency {w_u}%)", style="dim")
    header.append("   |   ", style="dim")
    header.append_text(
        format_low_energy_status(low_energy, low_energy_since, low_energy_hours, current_now)
    )
    header.append(f"   |   Tasks: {ranking.get('task_count', 0)} · Goals: {goal_count}", style="dim")

    console.print(
        Panel(
            header,
            title="[bold cyan]THE SYSTEM · Priority Dashboard[/bold cyan]",
            border_style="cyan",
            padding=(0, 1),
        )
    )

    ranked = ranking.get("all_tasks_ranked") or []
    if not ranked:
        console.print(
            Panel(
                "[dim]No pending tasks yet. Choose [bold]Add Task[/bold] to create one.[/dim]",
                border_style="dim",
            )
        )
        return

    table = Table(
        box=box.ROUNDED,
        show_header=True,
        header_style="bold cyan",
        expand=True,
    )
    table.add_column("#", justify="right", width=3, no_wrap=True)
    table.add_column("Quad", width=7, no_wrap=True)
    table.add_column("Task", ratio=3)
    table.add_column("Weight", width=8, no_wrap=True)
    table.add_column("Goal", ratio=2)
    table.add_column("Deadline", width=16, no_wrap=True)
    table.add_column("Do-Now", justify="right", width=7, no_wrap=True)

    for task in ranked:
        rank_str = str(task.get("rank", ""))
        quad_key = str(task.get("quadrant") or "Q4")
        quad_label, quad_style = _QUADRANT_STYLE.get(quad_key, (quad_key, "white"))

        title_text = Text(str(task.get("title") or "untitled"), style="bold white")
        if task.get("imminent"):
            title_text.append(" ")
            title_text.append("[IMMINENT]", style="bold red")
        if task.get("stalled_boost_applied"):
            title_text.append(" ")
            title_text.append("[STALLED BOOST]", style="bold yellow")
        if not task.get("fits_now", True):
            title_text.append(" ")
            title_text.append("[HEAVY FIT]", style="dim magenta")

        weight_raw = str(task.get("cognitive_weight") or "medium").lower()
        weight_label, weight_style = _WEIGHT_STYLE.get(
            weight_raw, (weight_raw, "white")
        )

        goal_name = task.get("goal_name")
        goal_text = Text(str(goal_name), style="cyan") if goal_name else Text("—", style="dim")

        deadline = task.get("deadline")
        deadline_text = Text(str(deadline), style="white") if deadline else Text("—", style="dim")

        dn = float(task.get("do_now_score") or 0.0)
        table.add_row(
            rank_str,
            Text(quad_label, style=quad_style),
            title_text,
            Text(weight_label, style=weight_style),
            goal_text,
            deadline_text,
            f"{dn:.2f}",
        )

    console.print(table)


def render_goals_table(
    console: Console,
    goal_rows: list[tuple[Goal, GoalStatus]],
    *,
    today: date | None = None,
) -> None:
    """Render atomic persona goals with live ``evaluate_goal()`` state."""
    current_day = today or date.today()
    if not goal_rows:
        console.print(
            Panel(
                "[dim]No persona goals yet. Choose [bold]Add Goal[/bold] to define what matters.[/dim]",
                title="[bold cyan]Atomic Persona Goals[/bold cyan]",
                border_style="dim",
            )
        )
        return

    table = Table(
        title="Atomic Persona Goals",
        box=box.ROUNDED,
        header_style="bold cyan",
        expand=True,
    )
    table.add_column("#", justify="right", width=3, no_wrap=True)
    table.add_column("Goal", ratio=3)
    table.add_column("Impact", width=8, no_wrap=True)
    table.add_column("State", width=11, no_wrap=True)
    table.add_column("Pending", justify="right", width=7, no_wrap=True)
    table.add_column("Last Done", justify="right", width=10, no_wrap=True)
    table.add_column("Snoozed", width=12, no_wrap=True)

    for idx, (goal, status) in enumerate(goal_rows, start=1):
        state_label, state_style = _GOAL_STATE_STYLE.get(
            status.state, (status.state.value, "white")
        )
        snoozed_text = (
            goal.snooze_until.isoformat()
            if is_snoozed(goal, current_day) and goal.snooze_until
            else "—"
        )
        table.add_row(
            str(idx),
            goal.text,
            f"{goal.impact}/5",
            Text(state_label, style=state_style),
            str(status.pending_count),
            f"{status.days_since_completion}d ago",
            snoozed_text,
        )

    console.print(table)
