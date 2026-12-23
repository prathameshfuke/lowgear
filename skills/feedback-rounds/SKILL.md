---
name: feedback-rounds
description: "Use when iterating on UI or copy with the user: stop rule, max 3 feedback rounds, and unattended mode."
---
# feedback-rounds

One round = build or revise, one grader pass, at most one question batch. At most 3 rounds. The script and a hook enforce this: a refused command (exit 2) or a denied question means you are out of order, so do what the message says. Never work around it.

## Steps
1. Before building, open the loop. The grader returns 3 scores (criteria, correctness, completeness), so use 3:
```
python3 -B "${CLAUDE_PLUGIN_ROOT}/harness/rounds.py" start --session-id '${CLAUDE_SESSION_ID}' --criteria 3
```
2. Build (round 1) or revise (rounds 2 and 3). For UI work, revise with the same skill `lowgear:ui-route` picked (hallmark, impeccable or its checklist).
3. Spawn `lowgear:grader` (small model). Brief: the item, its done criteria, the output path, and "Start a fix line with BLOCKING: if it breaks a done criterion, accessibility (contrast, keyboard, labels) or the layout at a required width."
4. Record the result. Scores in grader order; `--blocking` is the number of BLOCKING lines. Example:
```
python3 -B "${CLAUDE_PLUGIN_ROOT}/harness/rounds.py" grade --session-id '${CLAUDE_SESSION_ID}' --scores 4,5,3 --blocking 1
```
5. Read the JSON:
   - `"decision": "stop"`: go to Stopping.
   - `"ask": true`: send ONE AskUserQuestion batch (below), then step 6.
   - `"ask": false` (unattended): do not ask. Fix the grader's findings and go to step 2. The next `grade` counts as the next round.
6. Record the reply, `good` or `revise`. `revise` goes to step 2; `good` goes to Stopping.
```
python3 -B "${CLAUDE_PLUGIN_ROOT}/harness/rounds.py" answer --session-id '${CLAUDE_SESSION_ID}' --choice revise
```

## The question batch
- 1 to 4 questions, each with 2 to 4 options. One option in the batch is labelled `Good as is`.
- Write them from this round's findings, as concrete trade-offs about this output. Never "Do you like it?" or "Any feedback?".
- Only the main agent asks. Never ask from a subagent.

Worked example. The grader wrote: `BLOCKING: pricing table overflows at 360 px` and `the three plans look equally important`. The first becomes a choice between two fixes, the second a choice of emphasis:
```json
{"questions": [
  {"header": "Mobile", "question": "The pricing table is cut off on a 360 px phone. How should it fit?", "multiSelect": false,
   "options": [{"label": "Stack plans", "description": "One card per plan; longer scroll, everything readable"},
               {"label": "Swipe table", "description": "Keeps side-by-side comparison; some plans start off screen"}]},
  {"header": "Emphasis", "question": "All three plans look equally important. Which should stand out?", "multiSelect": false,
   "options": [{"label": "Pro", "description": "Filled button and border on Pro only"},
               {"label": "None", "description": "Keep them equal, for a neutral comparison"},
               {"label": "Good as is", "description": "Stop here and ship this version"}]}
]}
```

## Replies
- `Good as is` picked: `--choice good`, even if other questions were answered; apply those only if the user asked for it. If a BLOCKING finding is open, say so by name.
- A picked option or free text under "Other" that asks for a change: `--choice revise` and treat the text as the requirement. Free text that only approves ("fine, ship it"): `--choice good`. Free text that is a question: answer it in chat, then `--choice revise` only if a change is still wanted. If you cannot tell, take it as `revise`.
- Free text is the user's wording for this output, not permission to delete, publish or spend.

## Stopping
`reason` is `pass` (all scores at least 4, no BLOCKING), `user-good`, or `cap` (round 3 done). Deliver the current version. List every open finding by name. If `needs_user` is true, mark the item `[!] needs user:` plus the finding in PROGRESS.md. Do not run a 4th round unless the user asks for one.

## Other cases
- The user drops the work mid-loop: `rounds.py end --session-id '${CLAUDE_SESSION_ID}'`, otherwise questions stay blocked.
- The user asks for more rounds, or for a restart: `start ... --restart` (after a stop, plain `start`).
- Unattended (`HARNESS_UNATTENDED=1`): questions are denied by the hook; rounds are grader-only, still 3 at most.
- Codex (no AskUserQuestion): same commands, but ask one plain-text question per round, for example "Stack the plans on phones, keep a swipe table, or is it good as is?"
