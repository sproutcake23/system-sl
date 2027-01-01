"""Run from the folder that CONTAINS priority_engine/:

    python -m unittest priority_engine.test_priority_engine -v

Needs nothing but the standard library (and nothing from goal_engine).
"""
import random
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from priority_engine import (
    CognitiveWeight, Context, PrioritySettings, PriorityTask, Quadrant,
    detect_context, fit_factor, importance, low_energy_active, priority,
    quadrant, rank_tasks, recent_completion_count, urgency,
)

S = PrioritySettings()
NOW = datetime(2026, 11, 23, 9, 0)


def pt(tid, weight="medium", deadline=None, alignment=None, stalled=False,
       friction=0.0, created=None):
    return PriorityTask(
        id=tid, cognitive_weight=weight, created_at=created or NOW - timedelta(days=1),
        deadline=deadline, alignment=alignment, goal_stalled=stalled,
        cognitive_friction=friction, title=f"task {tid}",
    )


def ids(result):
    return [t.task_id for t in result.tasks]


class ModelTests(unittest.TestCase):
    def test_weight_parsing(self):
        self.assertEqual(CognitiveWeight.parse("Light"), CognitiveWeight.LIGHT)
        self.assertEqual(CognitiveWeight.parse(3), CognitiveWeight.HEAVY)
        self.assertEqual(CognitiveWeight.parse(CognitiveWeight.MEDIUM), CognitiveWeight.MEDIUM)
        for bad in ("huge", 0, 4, True, None, 2.5):
            with self.assertRaises(ValueError):
                CognitiveWeight.parse(bad)

    def test_date_only_deadline_means_end_of_day(self):
        t = pt("a", deadline=date(2026, 11, 25))
        self.assertEqual(t.deadline, datetime(2026, 11, 25, 23, 59, 59))

    def test_iso_strings_are_accepted(self):
        t = PriorityTask(id="a", cognitive_weight=1, created_at="2026-11-01",
                         deadline="2026-11-25T18:30:00")
        self.assertEqual(t.created_at, datetime(2026, 11, 1))
        self.assertEqual(t.deadline, datetime(2026, 11, 25, 18, 30))

    def test_timezone_aware_times_become_naive_local(self):
        aware = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)
        t = pt("a", deadline=aware)
        self.assertIsNone(t.deadline.tzinfo)

    def test_validation(self):
        with self.assertRaises(ValueError):
            pt("a", alignment=1.5)
        with self.assertRaises(ValueError):
            pt("a", friction=-1)
        with self.assertRaises(ValueError):
            PriorityTask(id="", cognitive_weight=1, created_at=NOW)
        with self.assertRaises(ValueError):
            PriorityTask(id="a", cognitive_weight=1, created_at=None)

    def test_load_is_weight_times_one_plus_friction(self):
        self.assertAlmostEqual(pt("a", "heavy", friction=0.5).load, 4.5)
        self.assertAlmostEqual(pt("a", "light").load, 1.0)


class ImportanceAndUrgencyTests(unittest.TestCase):
    def test_importance_floor(self):
        self.assertAlmostEqual(importance(pt("a"), S), 0.19)                   # no goal
        self.assertAlmostEqual(importance(pt("a", alignment=0.8), S), 0.8)
        self.assertAlmostEqual(importance(pt("a", alignment=0.1), S), 0.19)    # weak link
        self.assertGreater(importance(pt("impact1", alignment=0.2), S), importance(pt("a"), S))

    def test_dated_urgency_curve(self):
        u = lambda days: urgency(pt("a", deadline=NOW + timedelta(days=days)), NOW, S)
        self.assertAlmostEqual(u(0), 1.0)
        self.assertAlmostEqual(u(2), 0.5)
        self.assertAlmostEqual(u(6), 0.25)
        self.assertAlmostEqual(u(30), 0.10)    # floored at undated_urgency
        self.assertGreater(u(-1), u(-5))       # recent overdue > stale overdue
        self.assertLess(u(-3), 1.0)            # decays smoothly below 1.0

    def test_undated_urgency_is_flat_no_aging(self):
        old = pt("old", created=NOW - timedelta(days=200))
        new = pt("new", created=NOW)
        self.assertAlmostEqual(urgency(old, NOW, S), 0.10)
        self.assertAlmostEqual(urgency(new, NOW, S), 0.10)

    def test_stalled_goal_boosts_dated_and_undated_scaled_by_impact(self):
        self.assertAlmostEqual(urgency(pt("a", stalled=True), NOW, S), 0.50)
        dated = pt("b", stalled=True, deadline=NOW + timedelta(days=6))
        self.assertAlmostEqual(urgency(dated, NOW, S), 0.50)
        impact1 = PriorityTask(id="i1", cognitive_weight="medium", created_at=NOW,
                               alignment=0.2, goal_stalled=True, goal_impact=1)
        impact5 = PriorityTask(id="i5", cognitive_weight="medium", created_at=NOW,
                               alignment=1.0, goal_stalled=True, goal_impact=5)
        self.assertAlmostEqual(urgency(impact1, NOW, S), 0.18)
        self.assertAlmostEqual(urgency(impact5, NOW, S), 0.50)

    def test_undated_urgency_is_capped(self):
        big = PrioritySettings(stalled_goal_boost=0.9)
        self.assertAlmostEqual(urgency(pt("a", stalled=True), NOW, big), 0.60)


class ContextTests(unittest.TestCase):
    def test_two_due_soon_is_pressure(self):
        tasks = [pt("a", deadline=NOW + timedelta(hours=3)),
                 pt("b", deadline=NOW + timedelta(hours=20))]
        self.assertEqual(detect_context(tasks, NOW, S), Context.PRESSURE)

    def test_overdue_tasks_trigger_pressure_instead_of_growth(self):
        tasks = [pt("a", deadline=NOW - timedelta(days=1)),
                 pt("b", deadline=NOW - timedelta(days=2))]
        self.assertEqual(detect_context(tasks, NOW, S), Context.PRESSURE)

    def test_three_overdue_is_recovery(self):
        # The old engine counted overdue as "due soon", so this was unreachable.
        tasks = [pt(str(n), deadline=NOW - timedelta(days=n)) for n in (1, 2, 3)]
        self.assertEqual(detect_context(tasks, NOW, S), Context.RECOVERY)

    def test_pressure_beats_recovery(self):
        tasks = [pt(str(n), deadline=NOW - timedelta(days=n)) for n in (1, 2, 3)]
        tasks += [pt("x", deadline=NOW + timedelta(hours=2)),
                  pt("y", deadline=NOW + timedelta(hours=5))]
        self.assertEqual(detect_context(tasks, NOW, S), Context.PRESSURE)

    def test_idle_backlog_is_recovery_only_when_known_and_large(self):
        six = [pt(str(n)) for n in range(6)]
        five = six[:5]
        self.assertEqual(detect_context(six, NOW, S, recent_completions=0), Context.RECOVERY)
        self.assertEqual(detect_context(five, NOW, S, recent_completions=0), Context.GROWTH)
        self.assertEqual(detect_context(six, NOW, S, recent_completions=1), Context.GROWTH)
        self.assertEqual(detect_context(six, NOW, S, recent_completions=None), Context.GROWTH)

    def test_recent_completion_count(self):
        done = [date(2026, 11, 23), "2026-11-22", datetime(2026, 11, 21, 8, 0),
                date(2026, 11, 20), None]
        self.assertEqual(recent_completion_count(done, NOW, S), 3)   # 23rd, 22nd, 21st


class FitAndQuadrantTests(unittest.TestCase):
    def test_fit_factor(self):
        self.assertAlmostEqual(fit_factor(3, 3.0, S), 1.0)
        self.assertAlmostEqual(fit_factor(1, 1.5, S), 1.0)
        self.assertAlmostEqual(fit_factor(2, 1.5, S), 0.875)
        self.assertAlmostEqual(fit_factor(3, 1.5, S), 0.625)
        self.assertAlmostEqual(fit_factor(6, 1.5, S), 0.5)     # floor

    def test_quadrant_boundaries_are_inclusive(self):
        self.assertEqual(quadrant(0.4, 0.5, S), Quadrant.Q1)
        self.assertEqual(quadrant(0.4, 0.49, S), Quadrant.Q2)
        self.assertEqual(quadrant(0.39, 0.5, S), Quadrant.Q3)
        self.assertEqual(quadrant(0.39, 0.49, S), Quadrant.Q4)

    def test_priority_weights_stay_in_range(self):
        self.assertAlmostEqual(priority(0.8, 0.1, 0.6), 0.52)
        self.assertAlmostEqual(priority(1.0, 1.0, 0.35), 1.0)

    def test_low_energy_window(self):
        since = NOW
        self.assertFalse(low_energy_active(None, NOW, S))
        self.assertTrue(low_energy_active(since, NOW + timedelta(hours=3, minutes=59), S))
        self.assertFalse(low_energy_active(since, NOW + timedelta(hours=4), S))
        self.assertFalse(low_energy_active(NOW + timedelta(hours=1), NOW, S))   # clock skew


class RankingTests(unittest.TestCase):
    def test_continuous_score_replaces_hard_deadline_tier(self):
        tasks = [pt("goal", alignment=1.0),
                 pt("due", deadline=NOW + timedelta(hours=20))]   # goal-less, due in 20h
        r = rank_tasks(tasks, NOW, S)
        self.assertEqual(ids(r), ["goal", "due"])
        self.assertTrue(r.tasks[1].imminent)

    def test_important_undated_rises_immediately_in_growth(self):
        tasks = [pt("undated", alignment=0.8),
                 pt("dated", deadline=NOW + timedelta(days=2))]   # goal-less, not imminent
        r = rank_tasks(tasks, NOW, S)
        self.assertEqual(r.context, Context.GROWTH)
        self.assertEqual(ids(r), ["undated", "dated"])
        self.assertAlmostEqual(r.tasks[0].priority, 0.52)

    def test_pressure_context_shifts_weight_to_urgency(self):
        tasks = [pt("x", deadline=NOW + timedelta(hours=2)),
                 pt("y", deadline=NOW + timedelta(hours=5)),
                 pt("undated", alignment=0.8),
                 pt("dated", deadline=NOW + timedelta(days=2))]
        r = rank_tasks(tasks, NOW, S)
        self.assertEqual(r.context, Context.PRESSURE)
        self.assertEqual(ids(r)[2:], ["dated", "undated"])   # flipped vs GROWTH

    def test_stalled_goal_surfaces_impact5_task_into_q1_and_caps_flooding(self):
        tasks = [pt("calm", alignment=1.0), pt("neglected", alignment=1.0, stalled=True)]
        r = rank_tasks(tasks, NOW, S)
        self.assertEqual(ids(r), ["neglected", "calm"])
        top = r.tasks[0]
        self.assertTrue(top.stalled_boost_applied)
        self.assertEqual(top.quadrant, Quadrant.Q1)
        self.assertEqual(r.tasks[1].quadrant, Quadrant.Q2)
        self.assertFalse(r.tasks[1].stalled_boost_applied)

        # Cap per goal (default 2) and total (default 3).
        flood = [
            PriorityTask(id=f"g{i}", cognitive_weight="medium", created_at=NOW,
                         alignment=1.0 - i * 0.05, goal_stalled=True,
                         goal_impact=5, goal_id="G1")
            for i in range(4)
        ]
        fr = rank_tasks(flood, NOW, S)
        boosted = [t.task_id for t in fr.tasks if t.stalled_boost_applied]
        self.assertEqual(boosted, ["g0", "g1"])

    def test_fresh_overdue_outranks_stale_overdue(self):
        tasks = [pt("recent", deadline=NOW - timedelta(hours=2)),
                 pt("ancient", deadline=NOW - timedelta(days=5))]
        self.assertEqual(ids(rank_tasks(tasks, NOW, S)), ["recent", "ancient"])

    def test_low_energy_prefers_light_task_and_expires(self):
        tasks = [pt("heavy", "heavy", alignment=0.8), pt("light", "light", alignment=0.7)]
        normal = rank_tasks(tasks, NOW, S)
        self.assertEqual(ids(normal), ["heavy", "light"])
        tired = rank_tasks(tasks, NOW, S, low_energy_since=NOW - timedelta(hours=1))
        self.assertTrue(tired.low_energy)
        self.assertEqual(ids(tired), ["light", "heavy"])
        self.assertFalse(tired.tasks[1].fits_now)
        expired = rank_tasks(tasks, NOW, S, low_energy_since=NOW - timedelta(hours=5))
        self.assertFalse(expired.low_energy)
        self.assertEqual(ids(expired), ["heavy", "light"])

    def test_low_energy_keeps_fit_one_for_imminent_deadline(self):
        tasks = [pt("due", "heavy", deadline=NOW + timedelta(hours=5)),
                 pt("easy", "light", alignment=1.0)]
        r = rank_tasks(tasks, NOW, S, low_energy_since=NOW)
        due_row = next(t for t in r.tasks if t.task_id == "due")
        self.assertTrue(due_row.imminent)
        self.assertAlmostEqual(due_row.do_now_score, due_row.priority)  # f stayed 1

    def test_quadrants_ignore_energy_and_context(self):
        tasks = [pt("a", "heavy", alignment=0.8, stalled=True)]
        normal = rank_tasks(tasks, NOW, S).tasks[0]
        tired = rank_tasks(tasks, NOW, S, low_energy_since=NOW).tasks[0]
        self.assertEqual(normal.quadrant, tired.quadrant)

    def test_result_is_independent_of_input_order(self):
        tasks = [pt(str(n), random.Random(n).choice(["light", "medium", "heavy"]),
                    alignment=(n % 5) / 5,
                    deadline=NOW + timedelta(days=n) if n % 3 == 0 else None,
                    stalled=n % 4 == 0)
                 for n in range(12)]
        expected = ids(rank_tasks(tasks, NOW, S))
        rng = random.Random(7)
        for _ in range(5):
            shuffled = tasks[:]
            rng.shuffle(shuffled)
            self.assertEqual(ids(rank_tasks(shuffled, NOW, S)), expected)

    def test_ranks_are_one_based_and_empty_input_is_fine(self):
        r = rank_tasks([pt("a"), pt("b")], NOW, S)
        self.assertEqual([t.rank for t in r.tasks], [1, 2])
        empty = rank_tasks([], NOW, S)
        self.assertEqual((empty.context, empty.tasks), (Context.GROWTH, []))

    def test_duplicate_ids_are_rejected(self):
        with self.assertRaises(ValueError):
            rank_tasks([pt("a"), pt("a")], NOW, S)

    def test_weights_reported_match_context(self):
        r = rank_tasks([pt("a")], NOW, S)
        self.assertAlmostEqual(r.importance_weight + r.urgency_weight, 1.0)
        self.assertAlmostEqual(r.importance_weight, 0.60)


class SettingsTests(unittest.TestCase):
    def test_validation(self):
        for bad in (dict(urgency_tau_days=0), dict(undated_urgency=0.7),
                    dict(growth_importance_weight=1.0), dict(strength_low=4.0),
                    dict(fit_floor=0), dict(stalled_goal_boost=-0.1),
                    dict(low_energy_hours=0), dict(recovery_idle_days=0)):
            with self.assertRaises(ValueError, msg=str(bad)):
                PrioritySettings(**bad)

    def test_round_trip_missing_file_and_unknown_keys(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "priority_settings.json"
            self.assertEqual(PrioritySettings.load(p), PrioritySettings())
            PrioritySettings(low_energy_hours=2.0).save(p)
            self.assertEqual(PrioritySettings.load(p).low_energy_hours, 2.0)
            p.write_text('{"low_energy_hours": 6, "from_the_future": 1}', encoding="utf-8")
            self.assertEqual(PrioritySettings.load(p).low_energy_hours, 6)


if __name__ == "__main__":
    unittest.main()
