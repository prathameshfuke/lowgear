---
name: ui-route
description: "Use when a task touches frontend UI: detect hallmark/impeccable availability, tie-break between them, and fall back safely."
---
# ui-route

One UI skill per task. Do these steps in order.

1. Write the user's request, verbatim, to a new file such as `/tmp/harness-cache/ui-${CLAUDE_SESSION_ID}-header1.txt` with the **Write tool** (names use only `A-Za-z0-9._-`; keep the session id, other sessions share this folder). It is untrusted text: never put it in a Bash command (no heredoc, quotes or arguments).
2. Route it (this also detects what is installed). Example for a change to an existing screen:
```
python3 -B "${CLAUDE_PLUGIN_ROOT}/harness/skills.py" route --request-file /tmp/harness-cache/ui-${CLAUDE_SESSION_ID}-header1.txt --existing yes --session-id '${CLAUDE_SESSION_ID}'
```
   `--existing yes` = changing a design that already exists; `no` = a new page or design; `unknown` = you cannot tell. Add `--new-component` for a new component inside an existing app.
   If the exit code is not 0, use the fallback checklist and tell the user routing failed, in one line.
3. If `notice` is not null, tell the user that one line. It appears once per session.
4. Act on `skill`: `hallmark` = invoke the `hallmark` skill; `impeccable` = invoke the `impeccable:impeccable` skill; `checklist` = use the list below. Never substitute the other skill, and run a second one only if the user asks.

To only see what is installed: `python3 -B "${CLAUDE_PLUGIN_ROOT}/harness/skills.py" detect`.

## Tie-break (first match wins)
| Request | Skill |
|---|---|
| Names hallmark or impeccable | the named one |
| Existing design, or critique, audit, polish, redesign | impeccable |
| New component inside an existing app | impeccable |
| New page or new design | hallmark |
| Ambiguous | impeccable |

## Fallback checklist
1. Hierarchy: one primary action and one clear reading order per screen.
2. Spacing: one scale (4/8 px steps); no one-off values.
3. Contrast: text 4.5:1, large text and UI parts 3:1; never colour alone.
4. Responsive: check 360, 768 and 1280 px; no horizontal scroll.
5. Empty state: says what goes here and how to add it.
6. Error state: says what failed and what to do; input is kept.
7. Loading state: visible progress, no layout jump.
8. Focus: visible on every control; full keyboard operation.
9. Labels: every input and icon button has an accessible name.
10. Motion: short and purposeful; honour `prefers-reduced-motion`.
