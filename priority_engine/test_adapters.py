"""Run from the folder that CONTAINS both goal_engine/ and priority_engine/:

    python -m unittest priority_engine.test_adapters -v

Skipped automatically when goal_engine is not importable.
"""
import unittest
from datetime import date, datetime
from pathlib import Path

try:
    from goal_engine import COMPLETED, PENDING, Goal, Task
    from goal_engine import Settings as GoalSettings
    from priority_engine.adapters import goal_signals
    HAVE_GOAL_ENGINE = True
except ImportError:  # pragma: no cover
    HAVE_GOAL_ENGINE = False

from priority_engine import PrioritySettings, PriorityTask, Quadrant, rank_tasks

TODAY = date(2026, 11, 23)
NOW = datetime(2026, 11, 23, 9, 0)


@unittest.skipUnless(HAVE_GOAL_ENGINE, "goal_engine is not importable")
class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.gs = GoalSettings()
        self.goals = [
            Goal(id="stalled", text="Learn Docker", vector=[1.0, 0.0], impact=4,
                 created_at=date(2026, 10, 1)),
            Goal(id="ontrack", text="Stay fit", vector=[0.0, 1.0], impact=5,
                 created_at=date(2026, 10, 1)),
        ]
        self.tasks = [
            # goal "stalled": a pending task, last completion 10 days ago
            Task(id="s1", title="docker compose", created_at=date(2026, 11, 20),
                 goal_id="stalled", goal_match_score=0.65, goal_source="auto"),
            Task(id="s0", title="docker basics", created_at=date(2026, 10, 5),
                 status=COMPLETED, completed_at=date(2026, 11, 13),
                 goal_id="stalled", goal_match_score=0.65, goal_source="auto"),
            # goal "ontrack": finished something 2 days ago and has a pending task
            Task(id="o1", title="gym plan", created_at=date(2026, 11, 22),
                 goal_id="ontrack", goal_match_score=0.65, goal_source="auto"),
            Task(id="o0", title="run", created_at=date(2026, 11, 15),
                 status=COMPLETED, completed_at=date(2026, 11, 21),
                 goal_id="ontrack", goal_match_score=0.65, goal_source="auto"),
            # no goal at all
            Task(id="free", title="buy stationery", created_at=date(2026, 11, 22)),
        ]
        self.signals = goal_signals(self.tasks, self.goals, TODAY, self.gs)

    def test_alignment_and_stalled_flags(self):
        self.assertAlmostEqual(self.signals["s1"].alignment, 0.8)   # impact 4, r = 1
        self.assertTrue(self.signals["s1"].goal_stalled)
        self.assertAlmostEqual(self.signals["o1"].alignment, 1.0)
        self.assertFalse(self.signals["o1"].goal_stalled)
        self.assertIsNone(self.signals["free"].alignment)
        self.assertFalse(self.signals["free"].goal_stalled)

    def test_end_to_end_stalled_goal_outranks_on_track_goal(self):
        pending = [t for t in self.tasks if t.status == PENDING]
        view = [
            PriorityTask(id=t.id, cognitive_weight="medium", title=t.title,
                         created_at=t.created_at,
                         alignment=self.signals[t.id].alignment,
                         goal_stalled=self.signals[t.id].goal_stalled)
            for t in pending
        ]
        r = rank_tasks(view, NOW, PrioritySettings())
        by_id = {t.task_id: t for t in r.tasks}
        self.assertTrue(by_id["s1"].stalled_boost_applied)
        self.assertEqual(by_id["s1"].quadrant, Quadrant.Q2)   # I=0.8, U=0.42 (impact 4/5)
        self.assertEqual(by_id["o1"].quadrant, Quadrant.Q2)   # I=1.0, U=0.1
        self.assertEqual(by_id["free"].quadrant, Quadrant.Q4)  # baseline I, flat U
        # s1: 0.6*0.8 + 0.4*0.42 = 0.648   o1: 0.6*1.0 + 0.4*0.1 = 0.64   free: 0.154
        self.assertEqual([t.task_id for t in r.tasks], ["s1", "o1", "free"])

    def test_only_adapters_module_mentions_goal_engine(self):
        package_dir = Path(__file__).parent
        for path in package_dir.glob("*.py"):
            if path.name == "adapters.py" or path.name.startswith("test_"):
                continue
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("import goal_engine", text, path.name)
            self.assertNotIn("from goal_engine", text, path.name)


if __name__ == "__main__":
    unittest.main()
