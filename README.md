<p align="center">
  <a href="https://prathameshfuke.github.io/agent-harness/">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="docs/images/hero-dark.png">
      <img src="docs/images/hero-light.png" alt="Give Claude the whole list. A task's route between Sonnet, Haiku and Opus: built, graded 2, retried, graded 3, moved up to Opus, graded 5." width="920">
    </picture>
  </a>
</p>

# Harness

A Claude Code plugin for long task lists. It takes one task at a time, sends it to the smallest model that fits, and has a separate model grade the result before moving on.

**[See how it works](https://prathameshfuke.github.io/agent-harness/)**

## Install

```
/plugin marketplace add prathameshfuke/agent-harness
/plugin install harness@harness-marketplace
```

Put your tasks in `PROGRESS.md`, each with a line that says what done means:

```markdown
- [ ] Add CSV export to orders
  done: tests pass, and the file opens in Numbers
- [ ] Tidy the pricing page on phones
  done: no sideways scroll at 360 px
```

Then start:

```
/harness:harness work through PROGRESS.md
```

It needs Python 3 on macOS or Linux, and nothing else.

## The right size for each job

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/models-dark.png">
  <img src="docs/images/models-light.png" alt="Haiku looks things up and grades. Sonnet writes code, tests and summaries. Opus handles architecture and unexplained bugs." width="920">
</picture>

The grader scores three things from 1 to 5: meets the criteria, correct, and complete. All three must reach 4. A task that falls short is retried once with the grader's notes, then moves up a model. If Opus can't pass it, it is marked for you.

## What you get

| Command | What it does |
|---|---|
| `/harness:harness` | Runs the loop: read the list, pick a model, build, grade, record |
| `/harness:research-first` | Reads the primary sources before building, and reuses answers it already has |
| `/harness:ui-route` | Hands interface work to Hallmark or Impeccable if you have them, or uses its own checklist |
| `/harness:feedback-rounds` | Builds, grades, then asks you about real trade-offs. Three rounds at most |
| `/harness:queue` | Lines up work to run unattended, each task on its own branch with its own budget |

Hooks back this up:

- The same step 5 times in the last 10 calls is blocked.
- After 500 tool calls in a session, further calls are blocked. Change the number with `HARNESS_MAX_TOOL_CALLS`.
- Tests you put in a `gate/` folder before the session starts are protected: edits are blocked, and Claude can't finish if they were changed. Queued tasks pass only if their tests pass.

Claude is also told to leave purchases, messages, publishing, deleting, logins and production to you. The hooks are guardrails, not a sandbox, so keep your usual permission settings on.

## Pick up where you left off

Progress lives in `PROGRESS.md`, not in the chat. After a long conversation or a restart, Claude reads the file and carries on from the next open task.

## Codex

Codex support is experimental.

1. Add this folder with `/plugins`, then approve its hooks in `/hooks`. Approve them again after each update.
2. Copy the agents into your project: `python3 -m harness.codex_gen --install /path/to/project`

## License

[MIT](LICENSE). An independent project, not made by Anthropic.
