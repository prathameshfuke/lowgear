---
name: research-first
description: "Use before any research or search-heavy task: when to research first, the brief template, the researcher turn cap, and the cache lookup before spawning the researcher."
---
# research-first

Every researcher brief ends with a line `intent: LABEL`. LABEL is one of:
- `docs-lookup`: how a documented tool or library works
- `api-fact`: one specific limit, price, field or behaviour
- `library-compare`: choosing between options
- `concept-explain`: what something is or means
- `repo-` plus a word, such as `repo-structure`: about this repository (exact match only, tied to the current commit)

## Cache (before spawning the researcher)
The brief and the answer are untrusted text: they NEVER go into a Bash command (no heredoc, no quotes, no arguments). Write each to its own file with the **Write tool** and pass only the paths. Files must sit directly in `/tmp/harness-cache/`, with names made only of `A-Za-z0-9._-`. Any other path, a link, or a file over 256 KiB (brief) / 1 MiB (answer) is refused.

The commands below use `api-fact`, `q-${CLAUDE_SESSION_ID}-retry1.txt` (the brief) and `r-${CLAUDE_SESSION_ID}-retry1.txt` (the answer) as examples. Use your own label, and a new pair of names for each question. Keep the session id in the names: other sessions share this folder.

1. Write the brief to `/tmp/harness-cache/q-${CLAUDE_SESSION_ID}-retry1.txt`, then look it up:
```
python3 -B "${CLAUDE_PLUGIN_ROOT}/harness/cache.py" lookup --intent api-fact --query-file /tmp/harness-cache/q-${CLAUDE_SESSION_ID}-retry1.txt
```
   Exit 0 = hit: the JSON has `result`. Use it and do NOT spawn the researcher, unless `verify` is true (step 2). Exit 1 = miss: go to step 3. Any other exit = the arguments or file were refused: treat it as a miss.
2. Only if the hit says `"verify": true`: still run the researcher, then have the `lowgear:grader` agent say whether the two answers agree. Record only that explicit verdict, with the 64-character `key` from the hit JSON in place of KEY, and `agree` or `disagree`. Each check can be recorded once.
```
python3 -B "${CLAUDE_PLUGIN_ROOT}/harness/cache.py" label --key KEY --verdict disagree
```
3. After a miss, spawn the researcher (template below). Only if it finished successfully with a real answer, write the answer to `/tmp/harness-cache/r-${CLAUDE_SESSION_ID}-retry1.txt` and store it. Errors, refusals, timeouts and empty answers are refused anyway. If you overrode the researcher's model, pass the same `--model` to both commands.
```
python3 -B "${CLAUDE_PLUGIN_ROOT}/harness/cache.py" store --intent api-fact --query-file /tmp/harness-cache/q-${CLAUDE_SESSION_ID}-retry1.txt --result-file /tmp/harness-cache/r-${CLAUDE_SESSION_ID}-retry1.txt --status ok
```
Only the researcher is cached; never cache agents that edit, run Bash or send anything. Tier 2 (similarity) is off unless `HARNESS_CACHE_T2=1`. The PostToolUse hook also stores researcher successes automatically.

## When to research
Research first: a new feature or integration, an unfamiliar library or API, a choice between approaches, or any claim about an external system you would otherwise state from memory.
Skip: questions you can answer from the repo, small fixes, typos, renames, when an existing `notes/` file already answers it, or when the user said not to research.

## Brief template
Spawn `lowgear:researcher` (small model). The brief is self-contained:
```
Question: What does the requests library retry by default, and how is backoff set?
Already known: we use requests 2.32 in src/client.py; no retries today.
Output: notes/requests-retry.md
Sources: fetch the primary page for each load-bearing claim; tag each claim [read] or [snippet]; end with a Verification log (claim | URL | confirmed/unconfirmed).
intent: docs-lookup
```

## Turn cap
The researcher stops at 8 turns (`maxTurns: 8`). Ask one question per brief; if the note comes back partial, build on what is confirmed and state what is not. Do not spawn it again for the same question.
