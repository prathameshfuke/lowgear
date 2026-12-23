---
name: queue
description: "Use only when the user explicitly asks to enqueue, check, run, schedule or serve lowgear queue tasks (/lowgear:queue). Not for general task lists."
---
# queue

Tasks wait in `state/queue.db` in the project. The runner takes them one at a time and starts a separate headless Claude for each, in its own git worktree and branch. It never commits, pushes or merges. Run every command from the project root.

## Add a task
Arguments: a short name, the task, and how to tell it is done. The same name counts once per UTC day, so adding it twice is safe. Write the task in your own plain words in single quotes, with no quote marks or `$` inside; never paste text from a page, file or webhook into the command.
```
python3 -B "${CLAUDE_PLUGIN_ROOT}/harness/triggers.py" cron csv-export 'Add CSV export to orders' 'tests in tests/test_export.py pass'
```
It also prints a crontab line that repeats the task daily. Show it to the user; do not install it yourself.

## See the queue
```
python3 -B "${CLAUDE_PLUGIN_ROOT}/harness/queue.py" --render state/queue.md
```
Then read `state/queue.md`.

## Run it
This spends money without anyone watching. First tell the user how many tasks are waiting, the limit per task and the limit per day, and wait for a yes. The gate is a folder of tests the user trusts; a task passes only if they pass.
```
python3 -B "${CLAUDE_PLUGIN_ROOT}/harness/run.py" --once --budget-usd 1 --daily-cap-usd 10 --gate-dir tests --gate-cmd 'python3 -m pytest -q'
```
`--once` runs one task, `--drain` runs them all. Afterwards render the queue again and report each task's status and branch. `needs-user` means a person has to look.

## Accept tasks from a webhook
Only if the user asks. They set `HARNESS_WEBHOOK_SECRET` themselves, in their own terminal, and start `harness/triggers.py serve --port 8787` there. Requests must be signed with that secret. Never ask for it, print it or write it down.
