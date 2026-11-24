# System-SL Prioritization Logic — Complete Visual Report

> **Generated from the current working tree on 2026-11-19.**
>
> This report explains the prioritization code that is actually running today, plus the older vector-decay/gravity code that still exists in the repository. The two are clearly separated, because they are **not** the same system.

---

## 0. The most important finding first

There are **two generations** of prioritization logic in this repository:

| Generation | Where it lives | Is it used for ranking today? | What it does |
|---|---|---|---|
| **Live ranker** | `core/scoring.py` + `core/priority_engine_new.py::run_prioritization` | **Yes** | Deadline-first scoring: urgency + importance + quick win, then quadrants and manual drag order |
| **Legacy gravity/vector system** | `core/vector_converter.py`, `priority_engine_new.py` classes | **No** | Persona vector + temporal decay + fusion + gravity pull + context multipliers + old quadrants |

The live `run_prioritization()` **does not use** the persona vector, temporal decay, fusion weights, gravity formula, context profiles, or bandit weights. Those classes still exist, but nothing in the app calls them for ranking.

Embeddings are still used in one place: **importance suggestions** read `persona.json`, compare a task title to persona goals with MiniLM sentence embeddings, and write a suggested importance into `tasks.json`.

So the short version is:

```text
Live ranking today:
tasks.json ──> deadline-first scoring ──> quadrants ──> manual order ──> prioritize.json

Legacy code still present but not ranking:
persona.json + completed_tasks.json ──> vectors + decay + fusion ──> gravity pull
```

---

## 1. At-a-glance block diagram

```text
┌──────────────────────┐
│      tasks.json      │  id, title, deadline, importance,
│  (active task list)  │  effort, source, matched_goal
└──────────┬───────────┘
           │
           ▼
┌─────────────────────────────────────────────┐
│ ensure_importance_suggestions(tasks)        │
│                                             │
│ only tasks with importance_source="default" │
│ ask persona goals + MiniLM for a suggestion │
│ save all changed tasks in one write         │
└──────────┬──────────────────────────────────┘
           │
           ▼
┌─────────────────────────────────────────────┐
│ scoring.rank_tasks(tasks, now)              │
│                                             │
│ per task:                                   │
│   U = urgency(deadline, created_at)         │
│   I = (clamp(importance,1,5) - 1) / 4       │
│   Q = quick_win(effort_minutes)             │
│   S = 0.50·U + 0.35·I + 0.15·Q              │
│                                             │
│ quadrant from U and raw importance          │
│ reason from deadline, importance, effort    │
└──────────┬──────────────────────────────────┘
           │
           ▼
┌─────────────────────────────────────────────┐
│ sort by score, then deadline, then age      │
└──────────┬──────────────────────────────────┘
           │
           ▼
┌─────────────────────────────────────────────┐
│ group into Q1, Q2, Q3, Q4                   │
└──────────┬──────────────────────────────────┘
           │
           │  task_order.json ("manual" drag order)
           ▼
┌─────────────────────────────────────────────┐
│ per quadrant: dragged tasks first in saved  │
│ relative order, undragged tasks by score    │
└──────────┬──────────────────────────────────┘
           │
           ▼
┌─────────────────────────────────────────────┐
│ prioritize.json                             │
│ + GUI grouped list                          │
│ + chatbot context                           │
│ + background notifications                  │
└─────────────────────────────────────────────┘
```

A failure anywhere in the ranking path does not produce a partial result. It produces a **degraded payload** with a `_reason` and still writes `prioritize.json`.

---

## 2. Data model

### 2.1 A task

The important fields for prioritization are:

| Field | Type | Meaning |
|---|---|---|
| `id` | string | Stable task id. Preferred over title everywhere. |
| `title` | string | What the player sees and what the GUI sends to the embedding model. |
| `created_at` | ISO string | Used for no-deadline urgency and tie-breaking. |
| `deadline` | string or null | `YYYY-MM-DD`, ISO datetime, or null. |
| `category` | string | Bucket such as `study`, `general`. |
| `importance` | integer 1–5 | Raw importance. Default is `3`. |
| `importance_source` | `"default"`, `"suggested"`, `"user"` | Where the importance came from. |
| `matched_goal` | string or null | Goal text behind a suggested importance. |
| `effort_minutes` | integer or null | Estimated effort. Used only for quick-win scoring. |
| `source_id` | string or null | External id (for example Google Tasks). |

Tasks missing priority fields are migrated on read:

```text
importance       -> 3
importance_source -> "default"
matched_goal     -> null
effort_minutes   -> null
```

### 2.2 Files involved

| File | Read / write | Role |
|---|---|---|
| `tasks.json` | read and write | Active tasks. Suggestions are written back here. |
| `task_order.json` | read and write | `order` = last shown order; `manual` = the player’s drag order. |
| `prioritize.json` | write and read | Latest ranking snapshot. |
| `persona.json` | read | Persona answers used for goal-based importance suggestions. |
| `completed_tasks.json` | read (legacy only) | Completed history for temporal decay in the dormant vector system. |
| `vector_cache.json` | read/write (legacy only) | Cached fused user vector. |

---

## 3. The live ranking pipeline

The public entry point is:

```python
run_prioritization(display: bool = True) -> dict
```

It keeps the same name and signature. The live steps are below.

### 3.1 Step 1 — Load active tasks

```python
tasks = [t for t in load_tasks() if isinstance(t, dict)]
```

`load_tasks()` runs the schema migration so every task has the priority fields before scoring. If there are no tasks, the result is:

```python
empty_ranking("No tasks found")
```

### 3.2 Step 2 — Fill suggested importance for untouched tasks

```python
ensure_importance_suggestions(tasks)
```

Rules:

- Only `importance_source == "default"` is touched.
- `"user"` is never touched.
- `"suggested"` is never touched.
- If `persona.json` has no usable goals, nothing is written.
- For each default task, `suggest_importance(title)` returns `(importance, matched_goal, relevance)`.
- The changed tasks are saved with **one** `save_tasks(tasks)` call.

A subtle detail: if a persona exists and has goals, the suggestion function always returns a best goal and an importance band. It does not reject a weak match. A task can therefore become `"suggested"` even when the best match is poor. The band simply starts at importance `1` for weak relevance.

### 3.3 Step 3 — Score every task

```python
ranked = scoring.rank_tasks(tasks, now=datetime.now())
```

For each task, `score_task()` computes:

- `urgency`
- normalized `importance`
- `quick_win`
- total `score`
- `quadrant`
- `reason`

The raw 1–5 importance is saved separately before ranking, because scoring replaces `importance` with the normalized value:

```python
raw_importance = {task_key(task): task.get("importance") for task in tasks}
```

After ranking, `_ranked_task_payload()` restores the raw 1–5 value in the output.

### 3.4 Step 4 — Sort

`rank_tasks()` sorts by:

1. **Score descending.**
2. **Earlier deadline first.** Tasks without a deadline go last.
3. **Older `created_at` first.** Missing `created_at` counts as oldest.
4. Python’s stable sort preserves the input order if everything is equal.

### 3.5 Step 5 — Group into quadrants

Each ranked task already has a `quadrant` from `score_task()`. The pipeline groups them:

```python
quadrant_tasks = {q: [] for q in QUADRANTS}
for task in payload_tasks:
    quadrant_tasks[task["quadrant"]].append(task)
```

The global `all_tasks_ranked` list remains in pure score order.

### 3.6 Step 6 — Apply the manual drag order inside each quadrant

The player’s drag order is read from `task_order.json`:

```python
manual_order = load_manual_order()
```

Then each quadrant is reordered independently:

```python
_order_quadrant(q_tasks, manual_order)
```

The exact rule is:

1. Start with the quadrant’s score-ranked list.
2. Find the tasks the player dragged.
3. Put those dragged tasks first, in their saved relative order.
4. Append the undragged tasks in their original score order.

Example:

```text
score order inside Q1:   N, A, B, M
player drag order:       B, A

dragged tasks first:     B, A
undragged in score order: N, M
final Q1 order:          B, A, N, M
```

This is intentionally different from the old global `apply_manual_order()` interleaving. The local `_order_quadrant()` extracts the dragged relative order and then appends the rest by score.

### 3.7 Step 7 — Write `prioritize.json`

The payload is written atomically with `atomic_write_json()`.

Top-level keys:

```text
generated_at
task_count
quadrant_counts
quadrants
all_tasks_ranked
_reason          only on a degraded result
```

Each ranked task contains exactly:

```text
id
title
category
deadline
created_at
importance          raw 1..5
importance_source
matched_goal
effort_minutes
urgency
quick_win
score
quadrant
reason
```

`quadrants[q]` contains:

```text
name
icon
subtitle
tasks
```

### 3.8 Degraded path

If ranking raises for any reason:

```python
result = empty_ranking(f"Prioritization failed: {exc}")
```

The degraded payload has the same keys, all four quadrants, empty task lists, zero counts, and `_reason`.

It is **still written** to `prioritize.json`. A failure does not leave the previous snapshot in place.

`empty_ranking()` is also used for:

- no tasks found
- missing `prioritize.json`
- corrupt `prioritize.json`
- invalid JSON
- any ranking exception

---

## 4. The live scoring formulas

### 4.1 Deadline parsing

`parse_deadline_local(value)`:

- `None`, empty text, or garbage → `None`, never raises.
- `YYYY-MM-DD` → that local day at **23:59:59**.
- ISO datetime ending in `Z` → UTC (`+00:00`) then converted to local time and made naive.
- ISO datetime with an offset → converted to local time and made naive.
- Naive ISO datetime → treated as local and kept as is.

Examples:

```text
"2026-05-20"                  -> 2026-05-20 23:59:59
"2026-05-20T12:00:00Z"        -> local time equivalent
"2026-05-20T12:00:00+05:30"   -> local time equivalent
"2026-05-20T12:00:00"         -> 2026-05-20 12:00:00
"garbage"                     -> None
```

### 4.2 Urgency \(U\)

Let

\[
d = \frac{\text{deadline} - \text{now}}{86400}
\]

so \(d\) is **days until the deadline**, and negative \(d\) means overdue.

#### With a deadline

\[
U(d)=
\begin{cases}
\dfrac{0.8}{d+1}, & d \ge 0 \\[6pt]
0.8 + 0.2\cdot\dfrac{\min(-d,\;7)}{7}, & d < 0
\end{cases}
\]

Meaning:

- Due today: \(0.8/1 = 0.80\).
- 1 day left: \(0.8/2 = 0.40\).
- 3 days left: \(0.8/4 = 0.20\).
- 7 days left: \(0.8/8 = 0.10\).
- Overdue 1 day: \(0.8 + 0.2/7 \approx 0.8286\).
- Overdue 7 or more days: \(1.00\).
- The overdue ramp stops at the cap, so being 30 days overdue is not more urgent than 7 days overdue.

![Urgency curve](prioritization/urgency.svg)

*The live urgency curve. The dashed line is the urgent threshold \(U = 0.25\). Three days before the deadline the task is at \(0.20\), so it is not “urgent” yet. Two days before, it is \(0.2667\), so it is.*

#### Without a usable deadline

\[
U = 0.05 + 0.15\cdot\min\left(\frac{\text{age in days}}{14},\,1\right)
\]

where age is `now - created_at`, clamped at 0.

- Brand-new task: \(0.05\).
- 7 days old: \(0.125\).
- 14+ days old: \(0.20\).
- It can never cross the urgent threshold \(0.25\).

If `created_at` is missing, age is treated as 0.

### 4.3 Importance \(I\)

The raw stored importance is clamped to 1–5:

\[
I_{\text{raw}} = \operatorname{clamp}(\text{importance}, 1, 5)
\]

Missing, non-numeric, or non-finite importance becomes the default **3**.

It is then normalized to 0–1:

\[
I = \frac{I_{\text{raw}} - 1}{5 - 1} = \frac{I_{\text{raw}} - 1}{4}
\]

| Raw importance | Normalized \(I\) |
|---:|---:|
| 1 | 0.00 |
| 2 | 0.25 |
| 3 | 0.50 |
| 4 | 0.75 |
| 5 | 1.00 |

![Importance normalization](prioritization/importance.svg)

*Raw importance 1–5 is stretched to 0–1. The default value 3 lands exactly at 0.50.*

### 4.4 Quick win \(Q\)

`effort_minutes` is optional. Let \(e\) be the effort in minutes.

\[
Q(e)=
\begin{cases}
0.5, & e \text{ is unknown / invalid} \\[4pt]
1.0, & e \le 30 \\[4pt]
\dfrac{240-e}{240-30} = \dfrac{240-e}{210}, & 30 < e < 240 \\[6pt]
0.0, & e \ge 240
\end{cases}
\]

Examples:

| Effort | \(Q\) |
|---:|---:|
| unknown | 0.50 |
| 0–30 min | 1.00 |
| 60 min | 0.8571 |
| 72 min | 0.80 |
| 120 min | 0.5714 |
| 135 min | 0.50 |
| 180 min | 0.2857 |
| 240+ min | 0.00 |

![Quick-win curve](prioritization/quick_win.svg)

*Short tasks score 1, long tasks score 0, and unknown effort is neutral at 0.50.*

### 4.5 Total live score \(S\)

\[
\boxed{
S = 0.50\,U + 0.35\,I + 0.15\,Q
}
\]

The weights sum to 1, so \(S\) is in the range 0–1.

Interpretation:

- **50%** of the score is “how close is the deadline?”
- **35%** is “how important did the player / persona say this is?”
- **15%** is “is this a short, quick task?”

![Score contributions](prioritization/score_bars.svg)

*Each bar is a real example. The colored segments show exactly how much urgency, importance, and quick-win contribute to the final score.*

### 4.6 Quadrant rules

The quadrant is **not** based on the total score. It uses two independent thresholds:

\[
\text{urgent} = (U \ge 0.25)
\]

\[
\text{important} = (I_{\text{raw}} \ge 3)
\]

| Urgent? | Important? | Quadrant |
|---|---|---|
| Yes | Yes | **Q1 — DO NOW** |
| No | Yes | **Q2 — SCHEDULE** |
| Yes | No | **Q3 — DEFER** |
| No | No | **Q4 — CONSIDER DROPPING** |

```text
Is U >= 0.25 ?
├── yes ──> Is raw importance >= 3 ?
│           ├── yes ──> Q1  DO NOW
│           └── no  ──> Q3  DEFER
└── no  ──> Is raw importance >= 3 ?
            ├── yes ──> Q2  SCHEDULE
            └── no  ──> Q4  CONSIDER DROPPING
```

![Quadrant map](prioritization/quadrants.svg)

*The live quadrant map. A–F are the worked examples in the table below. The dashed lines are the actual thresholds: urgency 0.25 and raw importance 3.*

| Point | Example | \(U\) | Raw importance | \(I\) | \(Q\) | Score | Quadrant |
|---|---|---:|---:|---:|---:|---:|---|
| A | due today, importance 4, 30 min | 0.800 | 4 | 0.75 | 1.000 | 0.8125 | Q1 |
| B | 2 days overdue, importance 4, 60 min | 0.857 | 4 | 0.75 | 0.857 | 0.8196 | Q1 |
| C | due in 7 days, importance 4, 240 min | 0.100 | 4 | 0.75 | 0.000 | 0.3125 | Q2 |
| D | no deadline, 10 days old, importance 5, 15 min | 0.157 | 5 | 1.00 | 1.000 | 0.5786 | Q2 |
| E | due today, importance 1, 30 min | 0.800 | 1 | 0.00 | 1.000 | 0.5500 | Q3 |
| F | due in 7 days, importance 1, 240 min | 0.100 | 1 | 0.00 | 0.000 | 0.0500 | Q4 |

Notice point E: it has a higher total score than point C, but it is in **Q3**, not Q2, because its importance is low. Quadrant and score answer different questions:

- **Score** orders tasks within the list.
- **Quadrant** tells the player what kind of action the task needs.

### 4.7 The `reason` string

The reason is built from up to four parts, joined with `, `:

1. **Deadline part**
   - `no deadline`
   - `due today`
   - `due in {days}d`
   - `overdue by {days}d`
2. **Importance part**
   - `importance 4 (default)`
   - `importance 4 (suggested)`
   - `importance 4 (set by you)`
3. **Quick-win part** — added only when \(Q \ge 0.8\)
   - `quick win`
4. **Goal part** — added only when source is `"suggested"` and `matched_goal` is non-empty
   - `matches goal: finish thesis`

Examples:

```text
due today, importance 4 (set by you), quick win
due in 7d, importance 4 (suggested), matches goal: finish thesis
overdue by 2d, importance 4 (set by you)
no deadline, importance 3 (default)
```

### 4.8 Tie-breakers

If two tasks have exactly the same score:

1. The earlier deadline wins.
2. Tasks without a deadline go after tasks with one.
3. If both have deadlines, the older `created_at` wins.
4. Missing `created_at` counts as oldest.
5. If everything is equal, Python’s stable sort keeps input order.

---

## 5. Importance suggestions in detail

This is the only live place where embeddings influence ranking, indirectly: they write `importance` into `tasks.json`, and then the live scorer uses that importance.

### 5.1 Persona goals

`persona.json` contains responses like:

```json
{
  "responses": [
    {"answer": "learn python", "impact": 3},
    {"answer": "fitness", "impact": 2}
  ]
}
```

`load_goals()` turns each answer into:

\[
(g_i, a_i)
\]

where:

- \(g_i\) is the lowercased, stripped answer.
- \(a_i\) is the impact weight:
  - impact 1 → `0.33`
  - impact 2 → `0.67`
  - impact 3 → `1.00`

Empty answers are skipped. Missing or unreadable persona files produce an empty goal list.

### 5.2 Similarity

The MiniLM model `all-MiniLM-L6-v2` produces 384-dimensional normalized embeddings:

\[
e(g_i), \quad e(t)
\]

Because the vectors are normalized, the dot product is cosine similarity:

\[
\cos(g_i,t)=e(g_i)\cdot e(t)
\]

The impact-weighted similarity is:

\[
s_i = a_i \cdot \cos(g_i,t)
\]

The best goal is:

\[
i^* = \arg\max_i s_i
\]

The relevance is:

\[
r = s_{i^*}
\]

The matched goal is \(g_{i^*}\).

### 5.3 Relevance → importance band

The mapping uses `bisect_right` on:

```python
IMPORTANCE_BANDS = [0.10, 0.20, 0.30, 0.40]
```

So the intervals are:

\[
\text{importance} =
\begin{cases}
1, & r < 0.10\\
2, & 0.10 \le r < 0.20\\
3, & 0.20 \le r < 0.30\\
4, & 0.30 \le r < 0.40\\
5, & r \ge 0.40
\end{cases}
\]

![Importance bands](prioritization/importance_bands.svg)

*The suggestion band mapping. The lower edge of each band is inclusive: exactly 0.10 gives 2, exactly 0.20 gives 3, and so on.*

Example: if the best weighted cosine is \(r = 0.34\), the suggested importance is **4**. If no persona or no goals exist, the result is the default **3** with no matched goal.

### 5.4 What gets written

`ensure_importance_suggestions()` writes only for `"default"` tasks:

```text
importance       = suggested band
matched_goal     = best goal text
importance_source = "suggested"
```

It does **not** overwrite `"user"` or `"suggested"` tasks.

The GUI add/edit dialogs follow the same idea: they run the suggestion on a background thread, show `Suggested: 4 (matches goal: ...)`, and only auto-fill if the player has not changed the importance selector.

---

## 6. Manual drag order

### 6.1 File shape

`task_order.json`:

```json
{
  "order": ["id-a", "id-b", "id-c"],
  "manual": ["id-b", "id-a"]
}
```

- `order` is the last shown order.
- `manual` is the order the player actually dragged.
- Only `manual` influences ranking.
- Ids are preferred; old files with titles still match by title.

### 6.2 Merge algorithm

```text
input: quadrant tasks in score order, manual keys

if no manual keys:
    return score order

dragged = tasks whose id or title appears in manual
undragged = tasks not in manual

drag order = apply_manual_order(score order, manual)
dragged in drag order = filter drag order to only dragged tasks

return dragged in drag order + undragged in score order
```

Important: this is **per quadrant**. The global `all_tasks_ranked` list is never reordered by dragging. The engine’s within-quadrant merge is what keeps the drag useful.

### 6.3 Why ids come first

Titles can be edited or duplicated. Matching by `id` first means a renamed task keeps its place. Title matching remains as a fallback for old order files.

---

## 7. What consumes the ranking

| Consumer | What it reads | What it does |
|---|---|---|
| GUI `TasksWindow` | `quadrants`, `all_tasks_ranked`, `_reason` | Shows four grouped sections, reasons, and drag order. |
| Chat `dynamic_context` | `all_tasks_ranked` | Picks top tasks by `score`, labels priority by `quadrant`. |
| Background notifier | `prioritize.json` via `get_topn_task()` | Chooses up to 3 titles to notify. |
| Query helpers | `prioritize.json` | `load_latest_prioritization()`, `get_quadrant()`, `get_task_summary_for_chat()`. |

The chat context matches tasks by **id first**, then title, so a renamed task stays matched to its ranked entry. Old snapshots without ids fall back to title.

---

## 8. Legacy vector decay and gravity system

This section documents the older system because it is still in the repository and the user asked for the vector-decay formulas. **It is not used by the live `run_prioritization()`.**

### 8.1 What the legacy system was trying to do

It tried to model the player as a 384-dimensional vector:

- Persona answers describe who the player is.
- Recently completed tasks describe what the player is actually doing.
- Recent completions count more than old ones.
- The two vectors are fused.
- A task’s “gravity” grows with cognitive weight and semantic importance, and shrinks with time remaining.

### 8.2 Persona vector

`Real_worker._build_persona_blob()` repeats each answer by its impact:

```text
impact 1: "python"
impact 2: "python python"
impact 3: "python python python"
```

All answers are joined into one text blob. The blob is embedded:

\[
v_p = \frac{e(\text{blob})}{\|e(\text{blob})\|}
\]

`encode()` already asks MiniLM for normalized embeddings, so the norm is approximately 1.

### 8.3 Temporal decay of completed tasks

`Decay_stradegy` uses a **3-day half-life**:

\[
H = 3 \text{ days}
\]

\[
\lambda = \frac{\ln 2}{H} = \frac{\ln 2}{3} \approx 0.231049
\]

For a completed task with completion date \(c\):

\[
\Delta t = \max(0, \text{now} - c) \text{ in whole days}
\]

\[
w(c) = e^{-\lambda \Delta t}
\]

Properties:

- Completed today: \(w=1.0\).
- 3 days ago: \(w=0.5\).
- 6 days ago: \(w=0.25\).
- 9 days ago: \(w=0.125\).
- About 13 days ago: \(w \approx 0.05\).
- If \(w < 0.05\), the completed task is skipped entirely.

![Completion decay](prioritization/decay.svg)

*The legacy exponential decay. Three days halves the influence; around thirteen days the task is below the 0.05 cutoff and is ignored.*

### 8.4 Decay vector

For each completed task \(i\) that passes the cutoff:

- embed its title: \(e(t_i)\)
- compute its weight: \(w_i\)
- accumulate \(w_i e(t_i)\)

Then:

\[
v_d = \frac{\sum_i w_i\,e(t_i)}{\sum_i w_i}
\]

This is a weighted average of completed-task vectors. It is **not** re-normalized at this stage.

Example: two completed tasks with weights 0.5 and 0.25:

\[
v_d = \frac{0.5 e_1 + 0.25 e_2}{0.75}
= \frac{2}{3}e_1 + \frac{1}{3}e_2
\]

### 8.5 Coherence

Coherence measures whether the player’s stated persona and actual completed work point in the same direction:

\[
c = \max\left(0,\; \frac{v_p \cdot v_d}{\|v_p\|\|v_d\|}\right)
\]

- \(c=0\): no alignment, or no completed tasks.
- \(c=1\): perfectly aligned.

### 8.6 Fusion weights

Let \(n\) be the number of completed tasks included.

\[
m = 30 - 20c
\]

This is the dynamic midpoint:

- coherence 0 → midpoint 30
- coherence 0.5 → midpoint 20
- coherence 1 → midpoint 10

Then:

\[
x = 0.15(n - m)
\]

\[
w_d = \frac{0.80}{1+e^{-x}}
\]

\[
w_p = 1 - w_d
\]

If \(n=0\):

\[
w_p = 1.0,\quad w_d = 0.0
\]

The logistic curve means:

- More completed tasks gradually increase the influence of behavior.
- Higher coherence lowers the number of completions needed for behavior to matter.
- The decay weight never exceeds 0.80, so persona always keeps at least 20% influence.

![Fusion weights](prioritization/fusion_weights.svg)

*Legacy fusion weights. Each curve is a different persona/behavior coherence. The decay weight approaches the 0.80 ceiling; persona gets the rest.*

Example values:

| \(n\) | Coherence \(c\) | Midpoint \(m\) | \(x\) | \(w_d\) | \(w_p\) |
|---:|---:|---:|---:|---:|---:|
| 0 | any | — | — | 0.000 | 1.000 |
| 10 | 1.0 | 10 | 0.0 | 0.400 | 0.600 |
| 30 | 0.5 | 20 | 1.5 | 0.654 | 0.346 |
| 30 | 0.0 | 30 | 0.0 | 0.400 | 0.600 |
| 60 | 0.0 | 30 | 4.5 | 0.791 | 0.209 |

### 8.7 Fused user vector

\[
v = w_p v_p + w_d v_d
\]

Then L2 normalize:

\[
v = \frac{v}{\|v\|}
\]

If the norm is zero, the result is a zero vector. The fused vector is written to `vector_cache.json` with the source-file modification times, model name, and dimension.

The cache is invalidated when:

- `persona.json` is newer than the cache.
- `completed_tasks.json` is newer than the cache.
- the model name changed.
- the vector dimension changed.

### 8.8 Legacy gravity formula

For a task:

- \(W\) = cognitive weight inferred from the title.
- \(I\) = semantic importance (cosine alignment with the user vector).
- \(D\) = time remaining in days.
- \(\varepsilon = 0.1\).

The base pull is:

\[
P_{\text{base}} = \frac{W I}{D^2 + \varepsilon}
\]

The squared denominator is the “gravity” part: as the deadline gets close, \(D \to 0\), and the pull rises very fast.

![Legacy gravity pull](prioritization/gravity.svg)

*Legacy gravity pull for different \(W \cdot I\) products. The pull blows up near the deadline and collapses quickly as days remaining increase.*

Example with \(W=1, I=1\):

| \(D\) (days left) | \(P\) |
|---:|---:|
| 0.5 | \(1/(0.25+0.1)=2.857\) |
| 1 | \(1/(1+0.1)=0.909\) |
| 2 | \(1/(4+0.1)=0.2439\) |
| 7 | \(1/(49+0.1)=0.0204\) |

#### Cognitive weight \(W\)

The title is lowercased, typo-corrected, tokenized, and folded to base forms. Then:

\[
W = \operatorname{clamp}\left(0.5 + 0.15H - 0.10L,\; 0.1,\; 1.0\right)
\]

where:

- \(H\) = number of heavy verbs found (research, design, implement, debug, write, build, learn, …).
- \(L\) = number of light verbs found (check, reply, send, update, review, read, …).

Examples:

- No verbs: \(W = 0.5\).
- One heavy verb: \(W = 0.65\).
- Two heavy verbs: \(W = 0.80\).
- One light verb: \(W = 0.40\).

#### Semantic importance \(I\)

\[
I = 0.1 + 0.9\cdot\frac{\cos(e(t), v)+1}{2}
\]

The cosine is in \([-1,1]\), so:

- cosine \(-1\) → \(I=0.1\)
- cosine \(0\) → \(I=0.55\)
- cosine \(1\) → \(I=1.0\)

#### Time remaining \(D\)

With a deadline:

\[
D = \max(0,\; \text{days until deadline})
\]

Without a deadline:

\[
D = \max(0,\; 3 + 2W - \text{days since created})
\]

So the “natural window” is 3 to 5 days depending on cognitive weight.

### 8.9 Legacy context multipliers

`ContextEngine` detects one of three profiles:

| Profile | Detection rule | \(W\) multiplier | \(I\) multiplier | \(D\) multiplier |
|---|---|---:|---:|---:|
| `PRESSURE` | 2+ tasks due within 1 day | 1.0 | 0.6 | 0.5 |
| `RECOVERY` | 3+ overdue tasks, or more than 5 tasks and 0 completed today | 0.6 | 1.0 | 1.0 |
| `GROWTH` | otherwise | 1.0 | 1.8 | 2.0 |

Then:

\[
W_{\text{eff}} = W \cdot m_W
\]

\[
I_{\text{eff}} = I \cdot m_I
\]

\[
D_{\text{eff}} = D \cdot m_D
\]

\[
P_{\text{context}} =
\frac{W_{\text{eff}} I_{\text{eff}}}{D_{\text{eff}}^2 + \varepsilon}
\]

The optimizer’s confidence is fixed at 1.0, so:

\[
P_{\text{final}} = P_{\text{base}}(1-\text{conf}) + P_{\text{context}}\cdot\text{conf}
= P_{\text{context}}
\]

Example: \(W=1, I=1, D=2\).

| Profile | \(W_{\text{eff}}\) | \(I_{\text{eff}}\) | \(D_{\text{eff}}\) | \(P_{\text{context}}\) |
|---|---:|---:|---:|---:|
| PRESSURE | 1.0 | 0.6 | 1.0 | \(0.6/1.1=0.5455\) |
| RECOVERY | 0.6 | 1.0 | 2.0 | \(0.6/4.1=0.1463\) |
| GROWTH | 1.0 | 1.8 | 4.0 | \(1.8/16.1=0.1118\) |

### 8.10 Legacy pull normalization and quadrants

After scoring all tasks, the old system min-max normalized the pull:

\[
p = \frac{P_{\text{final}} - \min(P_{\text{final}})}{\max(P_{\text{final}}) - \min(P_{\text{final}})}
\]

If all pulls are equal, \(p = 0.5\).

The old quadrant rule used:

- high pull: \(p > 0.5\)
- high importance: \(I > 0.5\)

| High pull? | High importance? | Old quadrant |
|---|---|---|
| Yes | Yes | Q1 |
| No | Yes | Q2 |
| Yes | No | Q3 |
| No | No | Q4 |

The old system sorted globally by \(P_{\text{final}}\), applied the global manual order, and wrote a payload containing `context`, `bandit_confidence`, `bandit_weights`, `P_final`, `pull_normalized`, `semantic_score`, `context_applied`, and so on.

**That old payload is no longer produced by `run_prioritization()`.** The old classes remain in the file, but the live function bypasses them.

### 8.11 Why the legacy numbers are not in today’s ranking

The live ranker deliberately replaced the gravity path with a deterministic deadline-first formula:

- It needs no embedding model to rank tasks.
- It does not depend on completed-task history.
- It does not change behavior based on a detected context.
- It is easy to replay: pass any `now`, get the same scores.
- It keeps the player’s manual drag order inside quadrants.

The embedding model is still used for importance suggestions, because that is a separate, optional enhancement.

---

## 9. Complete worked example

Assume `now = 2026-05-20 12:00`.

### Task A — “Submit report”

```text
deadline: 2026-05-20          -> end of day, 11h59m left
importance: 4, source: user
effort: 30 minutes
```

\[
U = \frac{0.8}{(11.99/24)+1} \approx 0.8/1.4996 \approx 0.533
\]

\[
I = (4-1)/4 = 0.75
\]

\[
Q = 1.0
\]

\[
S = 0.5(0.533) + 0.35(0.75) + 0.15(1.0)
= 0.2665 + 0.2625 + 0.15
= 0.679
\]

Quadrant: urgency \(0.533 \ge 0.25\), importance \(4 \ge 3\) → **Q1**.

Reason:

```text
due today, importance 4 (set by you), quick win
```

### Task B — “Plan next semester”

```text
deadline: 2026-05-27          -> 7 days left
importance: 4, source: suggested, goal: finish thesis
effort: 240 minutes
```

\[
U = 0.8/(7+1)=0.10
\]

\[
I=0.75
\]

\[
Q=0
\]

\[
S=0.5(0.10)+0.35(0.75)+0.15(0)
=0.05+0.2625=0.3125
\]

Quadrant: urgency \(0.10 < 0.25\), importance \(4 \ge 3\) → **Q2**.

Reason:

```text
due in 7d, importance 4 (suggested), matches goal: finish thesis
```

### Task C — “Tidy downloads folder”

```text
deadline: none
created_at: 2026-05-10       -> 10 days old
importance: 2, source: user
effort: 15 minutes
```

\[
U=0.05+0.15\cdot\min(10/14,1)
=0.05+0.1071=0.1571
\]

\[
I=(2-1)/4=0.25
\]

\[
Q=1.0
\]

\[
S=0.5(0.1571)+0.35(0.25)+0.15(1)
=0.0786+0.0875+0.15
=0.3161
\]

Quadrant: urgency \(0.1571<0.25\), importance \(2<3\) → **Q4**.

Reason:

```text
no deadline, importance 2 (set by you), quick win
```

### Ordering

If these three tasks are in the same ranking run:

```text
Scores: A 0.679, C 0.3161, B 0.3125
Global score order: A, C, B
Quadrants: A Q1, B Q2, C Q4
```

The global list is `A, C, B`. The quadrant lists are:

```text
Q1: A
Q2: B
Q3: empty
Q4: C
```

If the player drags C above A inside a different run, the manual order only affects their own quadrants, never the global score list.

---

## 10. Edge cases and failure behavior

| Situation | Result |
|---|---|
| No tasks | Degraded payload, `_reason="No tasks found"`, still written. |
| Missing / corrupt `prioritize.json` | Query functions return degraded payload with `_reason`. |
| Ranking exception | Degraded payload with `_reason="Prioritization failed: ..."`, still written. |
| No persona / no goals | No suggestions. Default importance stays 3. |
| Suggestion failure for one task | That task is skipped; others continue. |
| Missing importance | Default 3 → normalized 0.5. |
| Importance outside 1–5 | Clamped to 1 or 5. |
| Missing effort | Quick win 0.5. |
| Effort 0 or negative | \(e \le 30\) → quick win 1.0. |
| Effort non-numeric | Quick win 0.5. |
| Missing / garbage deadline | Treated as no deadline; age-based urgency. |
| No deadline and no `created_at` | Urgency 0.05; never urgent. |
| Overdue more than 7 days | Urgency capped at 1.0. |
| Dragged task no longer exists | It simply does not appear in the quadrant merge. |
| Task renamed | Manual order and ranking lookup prefer id, so it still matches. |
| Duplicate titles | Ids prevent ambiguity in ranking and drag order. |

---

## 11. Tuning knobs

All live tunables live in `core/ranking_config.py`.

| Constant | Current value | Effect |
|---|---:|---|
| `WEIGHTS["urgency"]` | 0.50 | Share of score from deadline proximity. |
| `WEIGHTS["importance"]` | 0.35 | Share of score from importance. |
| `WEIGHTS["quick_win"]` | 0.15 | Share of score from effort. |
| `URGENT_THRESHOLD` | 0.25 | Minimum urgency for Q1/Q3. |
| `IMPORTANT_THRESHOLD` | 3 | Minimum raw importance for Q1/Q2. |
| `URGENCY_DUE_SCALE` | 0.8 | Urgency exactly at the deadline. |
| `OVERDUE_CAP_DAYS` | 7 | Overdue days needed to reach urgency 1.0. |
| `NO_DEADLINE_URGENCY_MIN` | 0.05 | Urgency of a brand-new undated task. |
| `NO_DEADLINE_URGENCY_MAX` | 0.20 | Maximum urgency for undated tasks. |
| `NO_DEADLINE_RAMP_DAYS` | 14 | Days to reach the undated maximum. |
| `QUICK_WIN_FULL_MINUTES` | 30 | At or below this, quick win = 1.0. |
| `QUICK_WIN_ZERO_MINUTES` | 240 | At or above this, quick win = 0.0. |
| `QUICK_WIN_NEUTRAL` | 0.5 | Quick win when effort is unknown. |
| `QUICK_WIN_REASON_THRESHOLD` | 0.8 | Quick-win score needed to add “quick win” to the reason. |
| `DEFAULT_IMPORTANCE` | 3 | Importance for missing / untouched tasks. |
| `IMPORTANCE_BANDS` | `[0.10, 0.20, 0.30, 0.40]` | Relevance boundaries for suggestion bands. |
| `IMPACT_WEIGHTS` | `{1: .33, 2: .67, 3: 1.0}` | Persona impact multipliers. |

---

## 12. Test coverage map

| Test file | What it protects |
|---|---|
| `tests/test_scoring.py` | Deadline parsing, urgency curves, overdue cap, no-deadline ramp, quick win, importance normalization, quadrants, reasons, tie-breakers. |
| `tests/test_engine_wiring.py` | Six tasks across all quadrants, payload shape, manual order per quadrant, degraded payload, query helpers, suggestions leaving user tasks untouched. |
| `tests/test_ranking_order.py` | Drag order vs ranking output, legacy title matching, removal cleanup. |
| `tests/test_tasks_schema.py` | Importance/effort schema, migration, edit semantics, `clear_effort`. |
| `tests/test_worker_threads.py` | Ranking runs off the GUI thread; refresh coalescing. |
| `tests/test_chat_context.py` | Chat consumer reads ranked tasks correctly. |

Run the full suite with:

```bash
.venv/bin/pytest -q
```

---

## 13. Glossary

| Term | Plain meaning |
|---|---|
| **Urgency** | How close the deadline is, on a 0–1 scale. Overdue tasks approach 1. |
| **Importance** | How much the task matters, stored 1–5 and normalized to 0–1 for scoring. |
| **Quick win** | A short task that can be finished fast, on a 0–1 scale. |
| **Quadrant** | A decision category: do now, schedule, defer, or drop. |
| **Manual order** | The order the player created by dragging tasks. |
| **Persona vector** | A 384-number representation of the player’s onboarding answers. |
| **Decay vector** | A 384-number representation of recently completed tasks, with older completions counting less. |
| **Coherence** | Cosine similarity between the persona vector and the decay vector. |
| **Fusion** | Blending persona and decay vectors into one user vector. |
| **Gravity pull** | Legacy formula \(W I/(D^2+\varepsilon)\): importance divided by time remaining squared. |
| **Degraded payload** | A valid, empty ranking result with a `_reason`, used when ranking cannot run. |

---

## 14. Formula index

For quick reference, every live formula in one place:

\[
d = \frac{\text{deadline} - \text{now}}{86400}
\]

\[
U(d)=
\begin{cases}
\dfrac{0.8}{d+1}, & d \ge 0\\
0.8 + 0.2\cdot\dfrac{\min(-d,7)}{7}, & d < 0
\end{cases}
\]

\[
U_{\text{no deadline}} = 0.05 + 0.15\cdot\min\left(\frac{\text{age}}{14},1\right)
\]

\[
I = \frac{\operatorname{clamp}(\text{importance},1,5)-1}{4}
\]

\[
Q(e)=
\begin{cases}
0.5, & e \text{ unknown}\\
1.0, & e \le 30\\
\dfrac{240-e}{210}, & 30<e<240\\
0.0, & e \ge 240
\end{cases}
\]

\[
S = 0.50U + 0.35I + 0.15Q
\]

\[
\text{urgent} = U \ge 0.25
\]

\[
\text{important} = I_{\text{raw}} \ge 3
\]

Importance suggestion:

\[
s_i = a_i \cdot (e(g_i)\cdot e(t)), \quad i^*=\arg\max_i s_i, \quad r=s_{i^*}
\]

\[
\text{suggested importance} =
\begin{cases}
1, & r<0.10\\
2, & 0.10\le r<0.20\\
3, & 0.20\le r<0.30\\
4, & 0.30\le r<0.40\\
5, & r\ge 0.40
\end{cases}
\]

Legacy decay/fusion:

\[
\lambda = \frac{\ln 2}{3}, \quad w = e^{-\lambda \Delta t}
\]

\[
v_d = \frac{\sum_i w_i e(t_i)}{\sum_i w_i}
\]

\[
c = \max\left(0, \frac{v_p\cdot v_d}{\|v_p\|\|v_d\|}\right)
\]

\[
m = 30 - 20c, \quad x = 0.15(n-m)
\]

\[
w_d = \frac{0.80}{1+e^{-x}}, \quad w_p = 1-w_d
\]

\[
v = \frac{w_p v_p + w_d v_d}{\|w_p v_p + w_d v_d\|}
\]

Legacy gravity:

\[
P = \frac{W I}{D^2+0.1}
\]

\[
W = \operatorname{clamp}(0.5+0.15H-0.10L,\;0.1,\;1.0)
\]

\[
I = 0.1 + 0.9\cdot\frac{\cos(e(t),v)+1}{2}
\]

\[
D = \max(0,\text{days until deadline}) \quad \text{or} \quad D=\max(0, 3+2W-\text{age})
\]

\[
P_{\text{context}} =
\frac{(W m_W)(I m_I)}{(D m_D)^2+0.1}
\]

---

## 15. One-sentence summary

Today’s live prioritization is a transparent deadline-first score:

> **half urgency, thirty-five percent importance, fifteen percent quick-win ability**, then a quadrant decision and a within-quadrant manual order.

The vector-decay/gravity system still exists in the codebase and is documented above, but it is **not** part of today’s ranking path.
