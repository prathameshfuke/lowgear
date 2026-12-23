---
name: run
description: "Use only when the user explicitly invokes /lowgear:run or asks to run the PROGRESS.md task loop (route items to tiers, grade, record). Not for ordinary coding tasks."
---
# run

## Loop (one item at a time)
1. Read `PROGRESS.md` in the project root first, on every turn and after every compaction. It is the source of truth. If it is missing, create it with one `[ ]` line per task.
2. Take the top `[ ]` item. Do not start another until this one is `[x]` or `[!]`.
3. Before any work, make sure the item has a `done:` line with checkable criteria. If not, write it.
4. Route it, run it, grade it, record it (below), then continue.
5. Work you discover goes to the bottom of the queue, not into the current item.

## Route by size
| Task shape | Agent | Model size |
|---|---|---|
| Web search and reading, cited notes | `lowgear:researcher` | Small |
| Normal coding, tests, summaries, rote edits | `lowgear:worker` | Medium |
| Architecture, ambiguous debugging, synthesis, plans, final verdicts | `lowgear:thinker` | Large |
| Grading | `lowgear:grader` | Small |

Each agent file sets its own model. In Claude Code, small is Haiku, medium is Sonnet and large is Opus. In Codex the agents have no `lowgear:` prefix (`researcher`, `worker`, `thinker`, `grader`) and use the models chosen at install.

Unsure between two sizes: try the smaller. Every brief is self-contained: goal, input paths, output path and format, done criteria. Agents return conclusions, not dumps.

## Grade every item
- Spawn `lowgear:grader` with the item, its `done:` line and the output path. The doer never grades its own work.
- Pass = every score at least 4.
- Fail: retry once on the same size with the grader's notes. Fail again: move up one size. Fail on large: mark `[!] needs user`.
- Append one line to `evals/log.md`: `YYYY-MM-DD | item | tier | attempts | min score | pass/fail`.
- About every 10 items, read that log: route task types that keep escalating one tier up, and try the ones that always pass first time one tier down.

## Keep state on disk
Raw pages, logs and search dumps go in `notes/`; pass paths, not contents. After each item, `PROGRESS.md` alone must be enough to resume cold.

## Stop and ask
Purchases, sending messages, publishing, deleting, logins, anything touching production: mark the item `[!] needs user:` with what you need, and move to the next unblocked item.

## Related skills
- `lowgear:research-first`: before building something new or using an unfamiliar library or API.
- `lowgear:ui-route`: any UI task; picks one design skill.
- `lowgear:feedback-rounds`: iterating on UI or copy; grader plus user feedback, 3 rounds at most.
