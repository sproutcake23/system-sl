"""Calibrate goal_engine thresholds (t_low, t_high, t_ref) on real MiniLM scores
and preview priority_engine rankings before/after updating goal_settings.json.

Usage:
    uv run python scripts/calibrate_engines.py export
    # Edit calibration_pairs.json -> set "label": 0 (none), 1 (suggest), or 2 (auto)
    uv run python scripts/calibrate_engines.py fit --apply
"""
from __future__ import annotations

import argparse
import json
from datetime import date, datetime
from pathlib import Path

import numpy as np

from goal_engine import Goal, Settings as GoalSettings, make_goal
from priority_engine import PrioritySettings, rank_tasks
from priority_engine.adapters import goal_signals
from system_sl.core import goals as goals_mod
from system_sl.core import tasks as tasks_mod
from system_sl.core.vector_converter import make_embedder

PAIRS_FILE = Path("calibration_pairs.json")


def cosine(a: list[float], b: list[float]) -> float:
    va, vb = np.asarray(a, dtype=np.float32), np.asarray(b, dtype=np.float32)
    denom = float(np.linalg.norm(va) * np.linalg.norm(vb))
    return float(np.dot(va, vb) / denom) if denom > 0 else 0.0


def cmd_export() -> None:
    embed = make_embedder()
    goals = goals_mod.load_goals()
    if not goals:
        print("No goals in goals.json yet — using temporary sample goals for export.")
        goals = [
            make_goal("g1", "Build and tune autonomous quadcopter flight controller", 5, date.today(), embed),
            make_goal("g2", "Practice competitive programming and algorithms", 4, date.today(), embed),
            make_goal("g3", "Ship System-SL task prioritization release", 5, date.today(), embed),
            make_goal("g4", "Finish BTech CSE coursework and lab assignments", 4, date.today(), embed),
        ]

    active = tasks_mod.load_tasks()
    completed = tasks_mod.load_completed_tasks()
    titles = [t["title"] for t in active + completed if t.get("title")]

    if len(titles) < 12:
        titles += [
            "Calibrate Pixhawk EKF3 compass and optical flow sensor",
            "Test PWM motor outputs on F450 frame with oscilloscope",
            "Solve today's GeeksforGeeks POTD dynamic programming problem",
            "Upsolve Codeforces Div 2 C and D graph problems",
            "Fix PySide6 low-energy toggle countdown in TasksWindow",
            "Write unit tests for stalled goal urgency boost",
            "Submit Operating Systems lab report before 5 PM",
            "Prepare slides for Computer Networks seminar",
            "Buy groceries and fresh fruit for the week",
            "Book IRCTC train ticket home for semester break",
            "Clean up desktop wallpapers and Neovim plugins",
            "Pay hostel mess bill",
        ]

    rows = []
    for title in dict.fromkeys(titles):
        t_vec = embed(title)
        scored = sorted(
            ((g, cosine(t_vec, g.vector)) for g in goals),
            key=lambda pair: pair[1],
            reverse=True,
        )
        best_goal, best_score = scored[0]
        # Pre-fill a rough guess from current defaults so labeling is fast
        guess = 2 if best_score >= 0.50 else (1 if best_score >= 0.35 else 0)
        rows.append({
            "task_title": title,
            "best_goal": best_goal.text,
            "cosine": round(best_score, 4),
            "label": guess,  # 0 = unrelated (NONE), 1 = borderline (SUGGEST), 2 = clear match (AUTO)
        })

    PAIRS_FILE.write_text(json.dumps(rows, indent=2), encoding="utf-8")
    print(f"Wrote {len(rows)} pairs to {PAIRS_FILE}.")
    print("Review each item's 'label' (0=none, 1=suggest, 2=auto), then run: fit")


def midpoint_threshold(low_scores: list[float], high_scores: list[float], fallback: float) -> float:
    if not low_scores or not high_scores:
        return fallback
    # Maximize classification accuracy across candidate midpoints
    candidates = sorted(set(low_scores + high_scores))
    best_t, best_acc = fallback, -1.0
    for i in range(len(candidates) - 1):
        t = 0.5 * (candidates[i] + candidates[i + 1])
        correct = sum(s < t for s in low_scores) + sum(s >= t for s in high_scores)
        acc = correct / (len(low_scores) + len(high_scores))
        if acc > best_acc:
            best_acc, best_t = acc, t
    return round(float(best_t), 3)


def cmd_fit(apply_changes: bool) -> None:
    if not PAIRS_FILE.exists():
        raise SystemExit(f"Missing {PAIRS_FILE}. Run 'export' first.")

    rows = json.loads(PAIRS_FILE.read_text(encoding="utf-8"))
    s0 = [r["cosine"] for r in rows if r["label"] == 0]
    s1 = [r["cosine"] for r in rows if r["label"] == 1]
    s2 = [r["cosine"] for r in rows if r["label"] == 2]

    print(f"Counts -> label 0 (none): {len(s0)}, label 1 (suggest): {len(s1)}, label 2 (auto): {len(s2)}")
    for name, arr in [("label 0 (none)", s0), ("label 1 (suggest)", s1), ("label 2 (auto)", s2)]:
        if arr:
            print(f"  {name:18s}: min={min(arr):.3f}, median={np.median(arr):.3f}, max={max(arr):.3f}")

    cur = goals_mod.load_goal_settings()
    t_low = midpoint_threshold(s0, s1 + s2, cur.t_low)
    t_high = midpoint_threshold(s0 + s1, s2, cur.t_high)
    if t_high <= t_low:
        t_high = round(min(0.95, t_low + 0.10), 3)

    # t_ref: 75th percentile of strong matches so typical strong matches hit r = 1.0
    t_ref = round(float(np.percentile(s2, 75)), 3) if s2 else cur.t_ref
    t_ref = max(t_ref, round(t_high + 0.05, 3))

    calibrated = GoalSettings(
        plan_window_days=cur.plan_window_days,
        progress_window_days=cur.progress_window_days,
        t_low=t_low,
        t_high=t_high,
        t_ref=t_ref,
        model_name=cur.model_name,
    )

    print("\nProposed goal_settings.json values:")
    print(f"  t_low : {cur.t_low} -> {calibrated.t_low}")
    print(f"  t_high: {cur.t_high} -> {calibrated.t_high}")
    print(f"  t_ref : {cur.t_ref} -> {calibrated.t_ref}")

    # Dry-run ranking comparison on current pending tasks
    goals = goals_mod.load_goals()
    active = tasks_mod.load_tasks()
    if goals and active:
        all_gt = tasks_mod.load_all_goal_tasks()
        p_settings = goals_mod.load_priority_settings()
        now = datetime.now()
        for label_name, gs in [("BEFORE (defaults)", cur), ("AFTER (calibrated)", calibrated)]:
            sigs = goal_signals(all_gt, goals, now.date(), gs)
            p_views = [
                tasks_mod.to_priority_task(t, sigs[t["id"]])
                for t in active
                if t["id"] in sigs
            ]
            res = rank_tasks(p_views, now, p_settings)
            print(f"\nTop 5 tasks — {label_name} [context={res.context.value}]:")
            for item in res.tasks[:5]:
                print(
                    f"  #{item.rank} [{item.quadrant.value}] DN={item.do_now_score:.3f} "
                    f"(I={item.importance:.2f}, U={item.urgency:.2f}) — {item.title}"
                )

    if apply_changes:
        settings_path = tasks_mod.get_tasks_file_path().parent / "goal_settings.json"
        calibrated.save(settings_path)
        print(f"\nSaved calibrated settings to {settings_path}")
    else:
        print("\nDry run only. Re-run with --apply to write goal_settings.json.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["export", "fit"])
    parser.add_argument("--apply", action="store_true", help="Write calibrated values to goal_settings.json")
    args = parser.parse_args()
    if args.action == "export":
        cmd_export()
    else:
        cmd_fit(args.apply)
