"""Pure, dependency-free display metadata shared by Tasks GUI and Notification popup.

Deliberately imports nothing from Qt, NumPy, ``goal_engine``, or
``priority_engine`` so the lightweight ``--bg`` notifier can use the exact same
quadrant names, colors, context banners, badges, and "Why here?" explanations
as the main Tasks Matrix.
"""

from __future__ import annotations

CONTEXT_COLORS: dict[str, str] = {
    "growth": "#22c55e",
    "pressure": "#ef4444",
    "recovery": "#c084fc",
}

# Lower-chroma variants for light backgrounds. Saturated neon hues on white
# made the whole Tasks page read as a wall of green.
CONTEXT_LIGHT_COLORS: dict[str, str] = {
    "growth": "#2f7d63",
    "pressure": "#b4534b",
    "recovery": "#7c5fb0",
}


def context_color(key: str, *, is_dark: bool = True) -> str:
    palette = CONTEXT_COLORS if is_dark else CONTEXT_LIGHT_COLORS
    return palette.get(str(key or "growth").lower(), palette["growth"])


QUADRANT_DISPLAY: dict[str, dict[str, str]] = {
    "Q1": {
        "title": "DO NOW · FOCUS",
        "short": "DO NOW",
        "action": "DO FIRST",
        "subtitle": "High importance & urgent (or stalled core goal)",
        "icon": "quadrant_q1",
        "dark_accent": "#f87171",
        "light_accent": "#b4534b",
    },
    "Q2": {
        "title": "PLAN AHEAD",
        "short": "PLAN AHEAD",
        "action": "SCHEDULE",
        "subtitle": "High importance, flexible timing",
        "icon": "quadrant_q2",
        "dark_accent": "#4ade80",
        "light_accent": "#3f7d6b",
    },
    "Q3": {
        "title": "URGENT · LOW IMPACT",
        "short": "URGENT · LOW IMPACT",
        "action": "QUICK / DELEGATE",
        "subtitle": "Time-sensitive, not tied to a goal",
        "icon": "quadrant_q3",
        "dark_accent": "#fbbf24",
        "light_accent": "#9a6a2f",
    },
    "Q4": {
        "title": "BACKLOG / NOISE",
        "short": "BACKLOG",
        "action": "HOLD / DROP",
        "subtitle": "Low urgency & unlinked (or pending '?' goal)",
        "icon": "quadrant_q4",
        "dark_accent": "#94a3b8",
        "light_accent": "#64748b",
    },
}


def quadrant_accent(quadrant_key: str, *, is_dark: bool = True) -> str:
    cfg = QUADRANT_DISPLAY.get(str(quadrant_key or ""))
    if cfg is None:
        return "#94a3b8" if is_dark else "#64748b"
    return cfg["dark_accent"] if is_dark else cfg["light_accent"]


def format_context_banner(
    context_name: str,
    w_i: float = 0.6,
    w_u: float = 0.4,
    *,
    low_energy: bool = False,
) -> str:
    key = str(context_name or "growth").lower()
    imp_pct = int(round(float(w_i) * 100))
    urg_pct = int(round(float(w_u) * 100))
    if key == "pressure":
        text = f"▲ PRESSURE MODE — Deadlines lead today ({urg_pct}% U · {imp_pct}% I)"
    elif key == "recovery":
        text = f"◆ RECOVERY MODE — Clearing backlog ({imp_pct}% I · {urg_pct}% U)"
    else:
        text = f"● GROWTH MODE — Goals lead today ({imp_pct}% I · {urg_pct}% U)"
    if low_energy:
        text += "  ·  Low-Energy ON"
    return text


def is_core_goal_task(task: dict) -> bool:
    try:
        imp = float(task.get("importance") or 0.0)
    except (TypeError, ValueError):
        imp = 0.0
    return (
        bool(task.get("goal_name"))
        and not task.get("deadline")
        and not task.get("imminent")
        and imp >= 0.60
    )


def why_here_reason(task: dict) -> str:
    """Concise deterministic 4-7 word explanation for why a task is in its quadrant."""
    quad = str(task.get("quadrant") or "")
    q_label = QUADRANT_DISPLAY.get(quad, {}).get("short", quad or "LIST")
    goal_name = str(task.get("goal_name") or "").strip()
    short_goal = goal_name if len(goal_name) <= 18 else goal_name[:17].rstrip() + "…"
    imminent = bool(task.get("imminent"))
    stalled = bool(task.get("stalled_boost_applied"))
    has_dl = bool(task.get("deadline"))
    try:
        imp = float(task.get("importance") or 0.0)
    except (TypeError, ValueError):
        imp = 0.0

    if quad == "Q1":
        if imminent and goal_name:
            return f"Why {q_label}: Due soon, aligned to {short_goal}"
        if stalled:
            return f"Why {q_label}: Stalled high-impact goal"
        if goal_name and not has_dl:
            return f"Why {q_label}: High alignment to {short_goal}"
        return f"Why {q_label}: Urgent and important"
    if quad == "Q2":
        if stalled:
            return f"Why {q_label}: Stalled goal promoted for focus"
        if goal_name and imp >= 0.60 and not has_dl:
            return f"Why {q_label}: Core goal ({short_goal}), beats minor due"
        if goal_name:
            return f"Why {q_label}: Supports {short_goal}, low urgency"
        return f"Why {q_label}: Important, not yet urgent"
    if quad == "Q3":
        if imminent and not goal_name:
            return f"Why {q_label}: Due soon, no linked goal (low I)"
        if imminent:
            return f"Why {q_label}: Due soon, lower goal impact"
        if not goal_name:
            return f"Why {q_label}: Urgent, unlinked task (low I)"
        return f"Why {q_label}: Urgent, lower goal impact"
    if quad == "Q4":
        sug_name = str(task.get("suggested_goal_name") or "").strip()
        if sug_name and not goal_name:
            sc = task.get("suggested_goal_score")
            sc_txt = f" ({sc:.2f})" if isinstance(sc, (int, float)) else ""
            return f"Why {q_label}: Pending goal match{sc_txt}"
        if goal_name:
            return f"Why {q_label}: Weak goal match, low urgency"
        return f"Why {q_label}: Low urgency, unlinked goal"
    return f"Why {q_label}: Unranked task"


def compact_task_badges(meta: dict) -> list[tuple[str, str]]:
    """Return compact ``(label, kind)`` badges for a ranked task dict."""
    badges: list[tuple[str, str]] = []
    goal_name = meta.get("goal_name")
    goal_source = str(meta.get("goal_source") or "none")
    sug_name = meta.get("suggested_goal_name")
    if goal_name:
        if is_core_goal_task(meta):
            badges.append(("CORE GOAL", "core"))
        short = goal_name if len(goal_name) <= 16 else goal_name[:15].rstrip() + "…"
        src_mark = {"confirmed": "✓ ", "manual": "★ "}.get(goal_source, "")
        badges.append((f"{src_mark}{short}", "goal"))
    elif sug_name:
        badges.append(("PENDING GOAL", "suggest"))
        short = sug_name if len(sug_name) <= 14 else sug_name[:13].rstrip() + "…"
        badges.append((f"? {short}", "suggest"))

    if meta.get("stalled_boost_applied"):
        badges.append(("STALLED", "warn"))
    if meta.get("fits_now") is False:
        badges.append(("HEAVY", "warn"))
    if meta.get("imminent"):
        badges.append(("DUE", "alert"))
    else:
        dl = meta.get("deadline")
        if isinstance(dl, str) and len(dl) >= 10:
            badges.append((dl[5:10], "muted"))

    weight = str(meta.get("cognitive_weight") or "").lower()
    w_tag = {"light": "L", "medium": "M", "heavy": "H"}.get(weight)
    if w_tag:
        badges.append((w_tag, "muted"))
    return badges
