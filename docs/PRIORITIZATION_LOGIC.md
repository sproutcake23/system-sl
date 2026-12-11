# System-SL Prioritization Logic

> Describes the code running today. Earlier versions of this report covered a
> `core/scoring.py` ranker and a persona-vector/gravity system; both were
> removed when prioritization moved into the standalone `goal_engine` and
> `priority_engine` packages. Nothing below refers to those deleted systems.

## 0. The short version

```text
tasks.json + goals.json
    -> goal_engine: alignment + stalled-goal signals per task
    -> priority_engine: importance / urgency / priority / fit -> ranking
    -> prioritize.json (+ task_order.json for get_topn_task())
```

Callers (`frontend/gui/popup_windows.py`, `frontend/cli/app.py`,
`services/background_service.py`) all go through one entry point:
`run_prioritization()` in `src/system_sl/core/priority_engine_new.py`.

## 1. Where things live

| Piece | File |
|---|---|
| Orchestrator (load, convert, save) | `src/system_sl/core/priority_engine_new.py` (`run_prioritization`) |
| Task/goal storage and conversion | `src/system_sl/core/tasks.py`, `src/system_sl/core/goals.py` |
| Goal matching + alignment | `goal_engine/matching.py` |
| Goal state (stalled etc.) | `goal_engine/states.py`, `goal_engine/models.py`, `goal_engine/storage.py` |
| Goal-engine tunables | `goal_engine/settings.py` (`Settings`) |
| Scoring formulas | `priority_engine/scoring.py` (pure functions; `now` is passed in) |
| Context detection + weights | `priority_engine/context.py` |
| Ordering | `priority_engine/ranking.py` (`rank_tasks`) |
| Priority-engine tunables | `priority_engine/settings.py` (`PrioritySettings`) |
| goal→priority bridge | `priority_engine/adapters.py` (`goal_signals`; the only module in `priority_engine` allowed to import `goal_engine`) |
| Embeddings (MiniLM) | `src/system_sl/core/vector_converter.py` (`make_embedder`, `get_shared_model`) |

Data files (all under the config dir from `utils/paths.py`):
`tasks.json`, `completed_tasks.json`, `goals.json`, `goal_settings.json`,
`priority_settings.json`, `priority_state.json` (low-energy toggle),
`prioritize.json` (ranking snapshot), `task_order.json` (ranked id order,
read by `get_topn_task()`). `persona.json` is legacy: goals start empty even
if an old persona file exists (`tests/test_engine_wiring.py`).

## 2. Pipeline

`run_prioritization(display=True, *, now=None, goals=None, goal_settings=None,
priority_settings=None, low_energy_since=_UNSET)`:

1. Load active tasks (`load_tasks()`), completed tasks, goals, both settings
   objects, and the low-energy timestamp. Any argument may be injected
   (tests do this).
2. Convert every pending **and completed** task to a `goal_engine.Task`
   (`to_goal_task()`; completed ones are included so goal state can see
   recently finished work).
3. `goal_signals()` (adapters) computes, per task, a `GoalSignal`:
   `alignment` (only if the task has a `goal_id`) and whether its goal is
   currently STALLED.
4. Convert active tasks to `priority_engine.PriorityTask` (`to_priority_task()`):
   deadline parsed end-of-day, `cognitive_weight` light/medium/heavy → load
   1/2/3, alignment and stalled flag carried over.
5. `rank_tasks()` scores and orders them (§3–§5) and reports the detected
   context and weights.
6. Build the payload (§6), write `prioritize.json`, and record the ranked id
   order in `task_order.json` via `save_ranked_order()`. There is no manual
   drag-order merge anymore: `load_display_order`/`save_manual_order`/
   `load_manual_order` were removed (`tests/test_gui_stage4.py` pins this).

## 3. Scoring formulas (`priority_engine/scoring.py`)

```text
Importance  I = min(1, max(alignment, baseline_importance))   # no goal -> baseline
Urgency     U = dated:   overdue -> 1.0
                         else    1 / (1 + days_left / urgency_tau_days)
              undated: min(undated_urgency_cap,
                           undated_urgency + (stalled_goal_boost if goal STALLED))
Priority    P = w_I * I + (1 - w_I) * U                        # w_I from context (§4)
Load          = cognitive_weight * (1 + cognitive_friction)    # friction is 0 in v1
Fit         f = 1 if load <= strength
              else max(fit_floor, 1 - fit_penalty_per_unit * (load - strength))
Do-now      DN = P * f
```

Imminent tasks (deadline within `imminent_window_hours`, or overdue) always
keep `f = 1`: a deadline is never hidden because of low energy.

### Alignment (where I comes from)

`goal_engine.matching.alignment_score()`:

```text
rescaled = clamp((cosine - t_low) / (t_ref - t_low), 0, 1)   # 0 at t_low, 1 at t_ref
alignment = (goal.impact / 5) * rescaled
```

- `cosine` is the task's stored `goal_match_score` against its **locked** goal.
- A manually assigned goal counts as full relevance (`rescaled = 1`).
- No goal, or no stored score, → alignment 0 (then floored by the baseline
  in `I`, so unlinked tasks are never 0).

## 4. Context and weights (`priority_engine/context.py`)

Checked in this order; context only changes the importance/urgency weights:

| Context | Condition | `w_I` (default) |
|---|---|---:|
| PRESSURE | ≥ `pressure_min_due_soon` (2) tasks due within the imminent window; overdue tasks do **not** count | 0.35 |
| RECOVERY | ≥ `recovery_min_overdue` (3) overdue, **or** > `recovery_min_pending` (5) pending with 0 completions in `recovery_idle_days` (3) | 0.45 |
| GROWTH | everything else | 0.60 |

Low energy: if the toggle in `priority_state.json` is younger than
`low_energy_hours` (4h), strength drops from `strength_normal` (3.0) to
`strength_low` (1.5), so medium/heavy tasks lose fit. Quadrants never change
with context or energy — they depend only on I and U.

## 5. Ordering and quadrants (`priority_engine/ranking.py`)

Sort key, in order:

1. Imminent tier first (due within the window or overdue).
2. Do-now score `DN`, descending.
3. Earlier deadline first (undated last).
4. Older task first (`created_at`), then task id.

Quadrants use thresholds `important: I >= 0.4`, `urgent: U >= 0.5`:

| Quadrant | Meaning |
|---|---|
| Q1 | DO NOW — important and urgent |
| Q2 | SCHEDULE — important, not urgent |
| Q3 | DEFER — urgent, not important |
| Q4 | CONSIDER DROPPING — neither |

## 6. Output: `prioritize.json`

```text
generated_at, context, importance_weight, urgency_weight, low_energy,
task_count, quadrant_counts, quadrants {Q1..Q4: {name, icon, subtitle, tasks}},
all_tasks_ranked
```

Each ranked task carries the stored task fields plus `rank`, `importance`,
`urgency`, `priority`, `do_now_score` (also aliased as `score`), `quadrant`,
`imminent`, `fits_now`, `load`, `stalled_boost_applied`, `goal_name`, and a
human-readable `reason` (`_build_reason()` in the orchestrator, e.g.
`"due 2026-12-12, weight: heavy, goal: Ship release, do-now 0.63"`).

Consumers: `load_latest_prioritization()`, `get_quadrant()`, and
`get_task_summary_for_chat()` (top-5 one-liners for the chat prompt) in
`priority_engine_new.py`; `get_topn_task()` in `tasks.py` reads the id order
from `task_order.json`.

**Degraded path:** any failure inside the pipeline is caught, logged, and
turned into `empty_ranking(reason)` — same shape, empty task lists, plus a
`_reason` field. A write failure is logged and swallowed the same way.

## 7. Goal matching when a task is created

Embeddings are still used, but for **goal assignment**, not importance
suggestions (that system is gone). `tasks.create_task_with_goal_match()`
embeds `title + description` (MiniLM via `vector_converter.make_embedder()`)
and calls `goal_engine.matching.match_task_to_goal()`:

| Best cosine | Outcome |
|---|---|
| ≥ `t_high` (0.50) | AUTO — assigned immediately (`goal_source="auto"`) |
| ≥ `t_low` (0.35) | SUGGEST — unassigned until the user confirms (`confirm_task_goal()`) |
| < `t_low` | NONE |

Automatic matching never overrides a `confirmed` or `manual` assignment.
Thresholds are calibrated with `scripts/calibrate_engines.py` (export →
label pairs → `fit --apply`), which also previews rankings.

## 8. Tuning knobs

Defaults live in the settings dataclasses; JSON files in the config dir
override them (`load_priority_settings()` / `load_goal_settings()`). Unknown
keys are ignored.

`priority_engine.PrioritySettings` (`priority_settings.json`):

| Constant | Default | Effect |
|---|---:|---|
| `urgency_tau_days` | 2.0 | Dated urgency decay: `U = 1/(1 + days_left/tau)` |
| `undated_urgency` | 0.10 | Flat urgency for undated tasks |
| `undated_urgency_cap` | 0.60 | Ceiling for undated urgency |
| `stalled_goal_boost` | 0.40 | Added to undated urgency when the goal is STALLED |
| `imminent_window_hours` | 24.0 | "Due soon" window (also the imminent sort tier) |
| `baseline_importance` | 0.30 | Importance floor for unlinked/weak tasks |
| `growth_importance_weight` | 0.60 | `w_I` in GROWTH |
| `pressure_importance_weight` | 0.35 | `w_I` in PRESSURE |
| `recovery_importance_weight` | 0.45 | `w_I` in RECOVERY |
| `pressure_min_due_soon` | 2 | Due-soon count that triggers PRESSURE |
| `recovery_min_overdue` | 3 | Overdue count that triggers RECOVERY |
| `recovery_min_pending` | 5 | Pending count for the idle-backlog RECOVERY rule |
| `recovery_idle_days` | 3 | Completion-free days for that rule |
| `strength_normal` / `strength_low` | 3.0 / 1.5 | Cognitive strength, normal vs low-energy |
| `fit_penalty_per_unit` | 0.25 | Fit lost per unit of load over strength |
| `fit_floor` | 0.5 | Minimum fit factor |
| `low_energy_hours` | 4.0 | Low-energy toggle auto-expiry |
| `important_threshold` / `urgent_threshold` | 0.40 / 0.50 | Quadrant cutoffs |

`goal_engine.Settings` (`goal_settings.json`):

| Constant | Default | Effect |
|---|---:|---|
| `t_low` | 0.35 | Below: no goal suggestion |
| `t_high` | 0.50 | At/above: auto-assign |
| `t_ref` | 0.65 | Cosine that rescales to full relevance |
| `plan_window_days` | 5 | No task planned this long → goal state Empty |
| `progress_window_days` | 7 | No task finished this long → Stalled/Empty |

## 9. Test coverage map

| Test file | What it protects |
|---|---|
| `priority_engine/test_priority_engine.py` | Scoring formulas, context detection, fit/low-energy, ordering, quadrants, input-order independence |
| `priority_engine/test_adapters.py` | `goal_signals()` bridge to `goal_engine` |
| `goal_engine/test_goal_engine.py` | Matching thresholds, alignment rescaling, manual/confirmed precedence, goal states |
| `tests/test_engine_wiring.py` | Orchestrator wiring: goal-signal injection, task creation outcomes (auto/suggest/none), low-energy toggle, degraded payload shape, due reminders |
| `tests/test_gui_stage4.py` | GUI consumption; pins that the removed shims (`core.ranking_config`, `core.importance`, manual-order helpers) stay gone |
| `tests/test_tasks_schema.py` | Task importance/effort schema, migration, edit semantics |

Run the full suite with:

```bash
QT_QPA_PLATFORM=offscreen uv run pytest -q
```

## 10. Glossary

- **Alignment** — 0..1 score of how strongly a task serves its locked goal.
- **Context** — GROWTH / PRESSURE / RECOVERY mode; picks the I/U weights.
- **Do-now score (DN)** — `P * fit`; the number the ordering sorts by.
- **Imminent** — due within the window or overdue; always fits, sorts first.
- **Load** — cognitive weight (1/2/3) times `(1 + friction)`; friction is 0 in v1.
- **Stalled boost** — extra urgency for undated tasks whose goal is STALLED.