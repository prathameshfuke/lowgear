<p align="center">
  <a href="https://prathameshfuke.github.io/lowgear/"><img src="docs/images/hero.png" alt="Lowgear. Start small, shift up. One task's route: a medium model builds it, a small one grades it 2, medium retries, small grades it 3, a large model takes over, small grades it 5." width="100%"></a>
</p>

# Lowgear

A harness for coding agents with long task lists. Every task starts on the smallest model that fits, and shifts up only when it has to. A separate grader checks each result before the next task starts.

**[Try the interactive version](https://prathameshfuke.github.io/lowgear/)**

## Works with

| Agent | Support | Small | Medium | Large |
|---|---|---|---|---|
| Claude Code | Supported | Haiku | Sonnet | Opus |
| Codex | Experimental | you choose | you choose | you choose |

The task list, the loop and the grading are plain Markdown and Python, so none of it depends on one company's models.

## Install

### Claude Code

```
/plugin marketplace add prathameshfuke/lowgear
/plugin install lowgear@lowgear
```

It needs Python 3 on macOS or Linux, and nothing else.

### Codex

Needs Python 3.11 or newer. It passes our own checks, but it hasn't been used in a live Codex session yet.

1. Get the files:

   ```
   git clone https://github.com/prathameshfuke/lowgear && cd lowgear
   ```

2. Add the agents to your project, with the model you want for each size:

   ```
   python3 -m harness.codex_gen --install ~/my-project --small MODEL --medium MODEL --large MODEL
   ```

   Leave out `--small` or `--large` and those agents use your session's model. Leave out `--medium` and it uses `gpt-5.3-codex`.

3. In Codex, add the folder with `/plugins`, then approve its hooks in `/hooks`. Approve them again after each update.

## Use it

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

## How it works

<img src="docs/images/loop.png" alt="Read the next open task, pick the smallest model that fits, build only this task, grade it with a separate grader, record it. If it doesn't pass: try again once with notes, shift up to the next size, then ask you." width="100%">

<img src="docs/images/models.png" alt="Small models look things up and grade. Medium models write code, tests and summaries. Large models handle architecture, unexplained bugs and big plans. Claude Code uses Haiku, Sonnet and Opus. Codex uses any models you name." width="100%">

<img src="docs/images/grading.png" alt="Three scores from 1 to 5: meets the criteria, correct, complete. Every score has to reach 4." width="100%">

- **It picks up where it left off.** Progress lives in `PROGRESS.md`, not in the chat.
- **No "done" without proof.** The builder is told to run the check, and the grader to run it again.
- **It stops going in circles.** The same step 5 times in 10 is blocked, and feedback ends after three rounds.
- **It leaves the risky parts to you.** It's told not to buy, send, publish, delete or log in to anything.

## Commands

| Command | What it does |
|---|---|
| `/lowgear:run` | Runs the loop: read, pick, build, grade, record |
| `/lowgear:research-first` | Reads the primary sources before building, and reuses answers it already has |
| `/lowgear:ui-route` | Hands interface work to Hallmark or Impeccable if you have them, or uses its own checklist |
| `/lowgear:feedback-rounds` | Builds, grades, then asks you about real trade-offs. Three rounds at most |
| `/lowgear:queue` | Lines up work to run unattended, each task on its own branch with its own budget |

## Protect your tests

Put tests in a `gate/` folder before the session starts. Edits to them are blocked, and the agent can't finish if they were changed. Queued tasks pass only if their tests pass.

These hooks are guardrails, not a sandbox, so keep your usual permission settings on.

## License

[MIT](LICENSE). An independent project, not made by Anthropic or OpenAI.
