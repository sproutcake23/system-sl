"""Run from the folder that CONTAINS goal_engine/:

    python -m unittest goal_engine.test_goal_engine -v

No model download needed: embeddings are faked with hand-made vectors.
"""
import math
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from goal_engine import (
    COMPLETED, PENDING, Goal, GoalState, MatchOutcome, ModelMismatchError,
    Settings, Task, alignment_score, apply_match, confirm_suggestion,
    due_reminders, evaluate_goal, load_goals, make_goal, match_task_to_goal,
    process_new_task, save_goals, set_goal_manually,
)

S = Settings()  # 5-day plan window, 7-day progress window, 0.35 / 0.50 / 0.65


def goal(gid="a", created=date(2026, 10, 1), vec=(1.0, 0.0, 0.0), impact=4, **kw):
    return Goal(id=gid, text=f"goal {gid}", vector=list(vec), impact=impact,
                created_at=created, **kw)


def task(tid, gid, created, status=PENDING, done=None, **kw):
    return Task(id=tid, title=f"task {tid}", created_at=created, status=status,
                completed_at=done, goal_id=gid, goal_source="auto", **kw)


def vec_with_cosine(c):
    """A unit vector whose cosine with [1,0,0] is c (and 0 with [0,1,0])."""
    return [c, 0.0, math.sqrt(1.0 - c * c)]


class StateTests(unittest.TestCase):
    def test_new_goal_has_grace_then_becomes_empty_on_day_5(self):
        g = goal(created=date(2026, 11, 1))
        day4 = evaluate_goal(g, [], date(2026, 11, 5), S)
        day5 = evaluate_goal(g, [], date(2026, 11, 6), S)
        self.assertEqual(day4.state, GoalState.ON_TRACK)
        self.assertFalse(day4.should_remind)
        self.assertEqual(day5.state, GoalState.EMPTY)
        self.assertTrue(day5.should_remind)

    def test_stalled_when_pending_but_nothing_finished_in_7_days(self):
        g = goal()
        tasks = [
            task("p", "a", date(2026, 11, 1)),
            task("c", "a", date(2026, 10, 5), COMPLETED, date(2026, 11, 10)),
        ]
        st = evaluate_goal(g, tasks, date(2026, 11, 20), S)  # 10 days since done
        self.assertEqual(st.state, GoalState.STALLED)
        self.assertEqual(st.pending_count, 1)
        self.assertIn("1 task waiting", st.message)

    def test_on_track_when_pending_and_finished_within_7_days(self):
        g = goal()
        tasks = [
            task("p", "a", date(2026, 11, 1)),
            task("c", "a", date(2026, 10, 5), COMPLETED, date(2026, 11, 14)),
        ]
        st = evaluate_goal(g, tasks, date(2026, 11, 20), S)  # 6 days since done
        self.assertEqual(st.state, GoalState.ON_TRACK)

    def test_completion_boundary_is_exactly_7_days(self):
        g = goal()
        tasks = [
            task("p", "a", date(2026, 11, 1)),
            task("c", "a", date(2026, 10, 5), COMPLETED, date(2026, 11, 13)),
        ]
        self.assertEqual(evaluate_goal(g, tasks, date(2026, 11, 19), S).state,
                         GoalState.ON_TRACK)   # 6 days
        self.assertEqual(evaluate_goal(g, tasks, date(2026, 11, 20), S).state,
                         GoalState.STALLED)    # 7 days

    def test_empty_reminder_stays_strict_after_recent_completion(self):
        # Finished 2 days ago, queue empty, last task added 6 days ago -> Empty.
        g = goal()
        tasks = [task("c", "a", date(2026, 11, 17), COMPLETED, date(2026, 11, 21))]
        st = evaluate_goal(g, tasks, date(2026, 11, 23), S)
        self.assertEqual(st.state, GoalState.EMPTY)
        self.assertTrue(st.should_remind)

    def test_adding_a_task_does_not_reset_the_completion_timer(self):
        g = goal()
        tasks = [
            task("c", "a", date(2026, 10, 5), COMPLETED, date(2026, 11, 1)),
            task("new", "a", date(2026, 11, 22)),   # added yesterday, still pending
        ]
        st = evaluate_goal(g, tasks, date(2026, 11, 23), S)
        self.assertEqual(st.state, GoalState.STALLED)

    def test_per_goal_window_overrides(self):
        tasks = [task("c", "a", date(2026, 11, 17), COMPLETED, date(2026, 11, 21))]
        today = date(2026, 11, 23)
        self.assertEqual(evaluate_goal(goal(), tasks, today, S).state, GoalState.EMPTY)
        relaxed = goal(plan_window_days=10)
        self.assertEqual(evaluate_goal(relaxed, tasks, today, S).state, GoalState.ON_TRACK)

    def test_other_goals_tasks_are_ignored(self):
        g = goal("a", created=date(2026, 11, 1))
        tasks = [task("x", "b", date(2026, 11, 8))]   # belongs to goal b
        st = evaluate_goal(g, tasks, date(2026, 11, 10), S)
        self.assertEqual(st.state, GoalState.EMPTY)
        self.assertEqual(st.pending_count, 0)

    def test_snooze_and_rate_limit(self):
        today = date(2026, 11, 20)
        base = dict(created=date(2026, 10, 1))
        self.assertFalse(evaluate_goal(
            goal(snooze_until=today + timedelta(days=3), **base), [], today, S
        ).should_remind)
        self.assertTrue(evaluate_goal(
            goal(snooze_until=today, **base), [], today, S      # snooze ended today
        ).should_remind)
        self.assertFalse(evaluate_goal(
            goal(last_reminded_at=today - timedelta(days=3), **base), [], today, S
        ).should_remind)
        self.assertTrue(evaluate_goal(
            goal(last_reminded_at=today - timedelta(days=7), **base), [], today, S
        ).should_remind)

    def test_due_reminders_lists_only_goals_that_need_one(self):
        today = date(2026, 11, 20)
        quiet = goal("quiet", created=today)  # brand new -> on track
        loud = goal("loud", created=date(2026, 10, 1))
        due = due_reminders([quiet, loud], [], today, S)
        self.assertEqual([g.id for g, _ in due], ["loud"])


class MatchingTests(unittest.TestCase):
    def setUp(self):
        self.goals = [goal("a", vec=(1, 0, 0)), goal("b", vec=(0, 1, 0))]

    def test_three_tiers(self):
        m = match_task_to_goal(vec_with_cosine(0.60), self.goals, S)
        self.assertEqual((m.outcome, m.goal_id), (MatchOutcome.AUTO, "a"))
        m = match_task_to_goal(vec_with_cosine(0.40), self.goals, S)
        self.assertEqual((m.outcome, m.goal_id), (MatchOutcome.SUGGEST, "a"))
        m = match_task_to_goal(vec_with_cosine(0.20), self.goals, S)
        self.assertEqual((m.outcome, m.goal_id), (MatchOutcome.NONE, None))

    def test_cutoffs_are_inclusive(self):
        s = Settings(t_low=0.6, t_high=0.8, t_ref=0.9)
        goals = [goal("a", vec=(1, 0, 0))]
        self.assertEqual(match_task_to_goal([3, 4, 0], goals, s).outcome,
                         MatchOutcome.SUGGEST)   # cosine exactly 0.6
        self.assertEqual(match_task_to_goal([4, 3, 0], goals, s).outcome,
                         MatchOutcome.AUTO)      # cosine exactly 0.8

    def test_picks_the_best_of_several_goals(self):
        m = match_task_to_goal([0.1, 0.9, 0.0], self.goals, S)
        self.assertEqual(m.goal_id, "b")

    def test_no_goals_means_no_match(self):
        m = match_task_to_goal([1, 0, 0], [], S)
        self.assertEqual((m.outcome, m.goal_id, m.score), (MatchOutcome.NONE, None, None))

    def test_apply_suggest_confirm_and_manual(self):
        t = Task(id="t", title="x", created_at=date(2026, 11, 1))
        suggest = match_task_to_goal(vec_with_cosine(0.40), self.goals, S)
        apply_match(t, suggest)
        self.assertIsNone(t.goal_id)                       # waiting for the user
        confirm_suggestion(t, suggest)
        self.assertEqual((t.goal_id, t.goal_source), ("a", "confirmed"))
        # A later automatic result must not override the user's decision.
        apply_match(t, match_task_to_goal([0, 1, 0], self.goals, S))
        self.assertEqual(t.goal_id, "a")
        set_goal_manually(t, "b")
        self.assertEqual((t.goal_id, t.goal_source), ("b", "manual"))

    def test_only_suggest_can_be_confirmed(self):
        t = Task(id="t", title="x", created_at=date(2026, 11, 1))
        auto = match_task_to_goal(vec_with_cosine(0.60), self.goals, S)
        with self.assertRaises(ValueError):
            confirm_suggestion(t, auto)

    def test_process_new_task_with_fake_embedder(self):
        fake = {"Practice Docker": vec_with_cosine(0.70)}
        t = Task(id="t", title="Practice Docker", created_at=date(2026, 11, 1))
        m = process_new_task(t, self.goals, lambda text: fake[text], S)
        self.assertEqual(m.outcome, MatchOutcome.AUTO)
        self.assertEqual((t.goal_id, t.goal_source), ("a", "auto"))
        self.assertEqual(len(t.vector), 3)

    def test_make_goal_embeds_text(self):
        g = make_goal("g1", "Learn Docker", 5, date(2026, 11, 1), lambda s: (1, 0, 0))
        self.assertEqual(g.vector, [1.0, 0.0, 0.0])


class AlignmentTests(unittest.TestCase):
    def setUp(self):
        self.goals = [goal("a", impact=4)]

    def _task(self, score, source="auto", gid="a"):
        return Task(id="t", title="x", created_at=date(2026, 11, 1), goal_id=gid,
                    goal_match_score=score, goal_source=source)

    def test_rescaling_endpoints_and_midpoint(self):
        self.assertAlmostEqual(alignment_score(self._task(0.65), self.goals, S), 0.8)
        self.assertAlmostEqual(alignment_score(self._task(0.35), self.goals, S), 0.0)
        self.assertAlmostEqual(alignment_score(self._task(0.50), self.goals, S), 0.4)

    def test_scores_above_t_ref_are_clipped(self):
        self.assertAlmostEqual(alignment_score(self._task(0.95), self.goals, S), 0.8)

    def test_manual_assignment_counts_as_full_relevance(self):
        self.assertAlmostEqual(
            alignment_score(self._task(0.10, source="manual"), self.goals, S), 0.8)

    def test_no_goal_or_deleted_goal_scores_zero(self):
        self.assertEqual(alignment_score(self._task(0.9, gid=None), self.goals, S), 0.0)
        self.assertEqual(alignment_score(self._task(0.9, gid="gone"), self.goals, S), 0.0)

    def test_impact_edits_apply_immediately(self):
        t = self._task(0.65)
        self.goals[0].impact = 2
        self.assertAlmostEqual(alignment_score(t, self.goals, S), 0.4)


class SettingsAndModelTests(unittest.TestCase):
    def test_settings_validation(self):
        with self.assertRaises(ValueError):
            Settings(t_low=0.6, t_high=0.5)
        with self.assertRaises(ValueError):
            Settings(plan_window_days=0)
        with self.assertRaises(ValueError):
            Settings(t_ref=0.30)   # not above t_low

    def test_settings_round_trip_and_missing_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "settings.json"
            self.assertEqual(Settings.load(p), Settings())       # missing -> defaults
            Settings(plan_window_days=3).save(p)
            self.assertEqual(Settings.load(p).plan_window_days, 3)

    def test_goal_validation(self):
        with self.assertRaises(ValueError):
            goal(impact=6)
        with self.assertRaises(ValueError):
            Goal(id="x", text="  ", vector=[1.0], impact=3, created_at=date(2026, 1, 1))

    def test_task_accepts_legacy_completed_entry(self):
        t = Task.from_dict({"id": "t1", "title": "Old task",
                            "created_at": "2026-11-01", "status": "completed",
                            "completed_at": "2026-11-05"})
        self.assertEqual(t.completed_at, date(2026, 11, 5))
        self.assertEqual(t.goal_source, "none")

    def test_task_dict_round_trip(self):
        t = Task(id="t", title="x", created_at=date(2026, 11, 1), vector=[0.1, 0.2],
                 goal_id="a", goal_match_score=0.5, goal_source="auto")
        self.assertEqual(Task.from_dict(t.to_dict()), t)


class StorageTests(unittest.TestCase):
    def test_round_trip_and_missing_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "sub" / "goals.json"
            self.assertEqual(load_goals(p, "m"), [])
            g = goal(snooze_until=date(2026, 12, 1))
            save_goals(p, [g], "m")
            self.assertEqual(load_goals(p, "m"), [g])

    def test_model_mismatch_refuses_to_load(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "goals.json"
            save_goals(p, [goal()], "old-model")
            with self.assertRaises(ModelMismatchError):
                load_goals(p, "new-model")


if __name__ == "__main__":
    unittest.main()
