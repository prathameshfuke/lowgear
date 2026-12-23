<p align="center">
  <a href="https://prathameshfuke.github.io/lowgear/"><img src="docs/images/hero.png" alt="Lowgear. Start small, shift up. One task's route: Sonnet builds it, Haiku grades it 2, Sonnet retries, Haiku grades it 3, Opus takes over, Haiku grades it 5." width="100%"></a>
</p>

# Lowgear

A Claude Code plugin for long task lists. Every task starts on the smallest model that fits, and shifts up only when it has to. A separate model grades each result before the next task starts.

**[Try the interactive version](https://prathameshfuke.github.io/lowgear/)**

## Install

```
/plugin marketplace add prathameshfuke/lowgear
/plugin install lowgear@lowgear
```

Put your tasks in `PROGRESS.md`, each with a line that says what done means:

```markdown
- [ ] Add CSV export to orders
  done: tests pass, and the file opens in a spreadsheet
- [ ] Tidy the pricing page on phones
  done: no sideways scroll at 360 px
```

Then put it in gear:

```
/lowgear:run work through PROGRESS.md
```

It needs Python 3 on macOS or Linux, and nothing else.

## How it works

<img src="docs/images/loop.png" alt="Read the next open task, pick the smallest model that fits, build only this task, grade it with a model that didn't build it, record it. If it doesn't pass: try again once with notes, shift up to the next model, then ask you." width="100%">

<img src="docs/images/models.png" alt="Haiku looks things up and grades. Sonnet writes code, tests and summaries. Opus handles architecture, unexplained bugs and big plans." width="100%">

<img src="docs/images/grading.png" alt="Three scores from 1 to 5: meets the criteria, correct, complete. Every score has to reach 4." width="100%">

<img src="docs/images/memory.png" alt="Progress lives in PROGRESS.md: done tasks are ticked, open ones are blank, and ones that need you are marked." width="100%">

<img src="docs/images/limits.png" alt="Built-in brakes: the same step 5 times in 10 is blocked, 3 feedback rounds, 8 turns per research question, and anything you can't take back is left to you." width="100%">

<img src="docs/images/choices.png" alt="Lowgear asks about real trade-offs, such as stacking pricing plans or swiping the table on a small phone." width="100%">

## Commands

| Command | What it does |
|---|---|
| `/lowgear:run` | Runs the loop: read, pick, build, grade, record |
| `/lowgear:research-first` | Reads the primary sources before building, and reuses answers it already has |
| `/lowgear:ui-route` | Hands interface work to Hallmark or Impeccable if you have them, or uses its own checklist |
| `/lowgear:feedback-rounds` | Builds, grades, then asks you about real trade-offs. Three rounds at most |
| `/lowgear:queue` | Lines up work to run unattended, each task on its own branch with its own budget |

## Protect your tests

Put tests in a `gate/` folder before the session starts. Edits to them are blocked, and Claude can't finish if they were changed. Queued tasks pass only if their tests pass.

These hooks are guardrails, not a sandbox, so keep your usual permission settings on.

## Codex

Codex support is experimental.

1. Add this folder with `/plugins`, then approve its hooks in `/hooks`. Approve them again after each update.
2. Copy the agents into your project: `python3 -m harness.codex_gen --install /path/to/project`

## License

[MIT](LICENSE). An independent project, not made by Anthropic.
