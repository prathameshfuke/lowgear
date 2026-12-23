---
name: harness
description: "Use only when the user explicitly invokes the harness or asks to run the PROGRESS.md task loop (route items to tiers, grade, record). Not for ordinary coding tasks."
---
# harness

## Loop (one item at a time)
1. Read `PROGRESS.md` in the project root first, on every turn and after every compaction. It is the source of truth. If it is missing, create it with one `[ ]` line per task.
2. Take the top `[ ]` item. Do not start another until this one is `[x]` or `[!]`.
3. Before any work, make sure the item has a `done:` line with checkable criteria. If not, write it.
4. Route it, run it, grade it, record it (below), then continue.
5. Work you discover goes to the bottom of the queue, not into the current item.

## Route by tier
| Task shape | Agent | Model |
|---|---|---|
| Web search and reading, cited notes | `harness:researcher` | Haiku |
| Normal coding, tests, summaries, rote edits | `harness:worker` | Sonnet |
| Architecture, ambiguous debugging, synthesis, plans, final verdicts | `harness:thinker` | Opus |
| Grading | `harness:grader` | Haiku |

Unsure between two tiers: try the smaller. Every brief is self-contained: goal, input paths, output path and format, done criteria. Agents return conclusions, not dumps.

## Grade every item
- Spawn `harness:grader` with the item, its `done:` line and the output path. The doer never grades its own work.
- Pass = every score at least 4.
- Fail: retry once on the same tier with the grader's notes. Fail again: escalate one tier. Fail at Opus: mark `[!] needs user`.
- Append one line to `evals/log.md`: `YYYY-MM-DD | item | tier | attempts | min score | pass/fail`.
- About every 10 items, read that log: route task types that keep escalating one tier up, and try the ones that always pass first time one tier down.

## Keep state on disk
Raw pages, logs and search dumps go in `notes/`; pass paths, not contents. After each item, `PROGRESS.md` alone must be enough to resume cold.

## Stop and ask
Purchases, sending messages, publishing, deleting, logins, anything touching production: mark the item `[!] needs user:` with what you need, and move to the next unblocked item.

## Related skills
- `harness:research-first`: before building something new or using an unfamiliar library or API.
- `harness:ui-route`: any UI task; picks one design skill.
- `harness:feedback-rounds`: iterating on UI or copy; grader plus user feedback, 3 rounds at most.
