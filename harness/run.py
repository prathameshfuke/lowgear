"""Headless runner: claim one queued task, run the host CLI in its own worktree, gate it, complete it.
--host claude (default) or codex (needs --model). Codex has not been run live: it is tested on a stub only.
The gate comes only from --gate-dir/--gate-cmd (never from repo files or model output). Never pushes, merges or commits:
the agent's changes stay in the worktree <db dir>/worktrees/<branch>. One runner per DB (flock).
Residual risks: those at the top of gate.py (same uid can reach the trusted gate dir); one gate per runner invocation."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if not __package__:  # run as a script: harness/ on sys.path would shadow stdlib `queue`
    sys.path[0] = str(ROOT)

import argparse, contextlib, datetime, fcntl, hashlib, json, math, os, re, shutil, signal, subprocess, tempfile, time

from harness import budget, gate, queue

EST = (50_000, 2_000)  # (input, output) tokens a retry must be able to afford
ESCALATE = "claude-opus-5-5"


def claude_cmd(binary, model, usd, a):
    return [binary, "-p", "--plugin-dir", str(ROOT), "--model", model, "--max-budget-usd", f"{usd:.4f}",
            "--max-turns", str(a.max_turns), "--output-format", "json", "--permission-mode", a.permission_mode,
            "--no-session-persistence"]


def claude_cost(out, model=None):
    """total_cost_usd if it is a finite number >= 0, else None (caller charges the whole budget)."""
    try:
        c = json.loads(out)["total_cost_usd"]
        return float(c) if type(c) in (int, float) and math.isfinite(c) and c >= 0 else None
    except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
        return None


def codex_cmd(binary, model, usd, a):
    # no dollar or turn flag exists: the cap is enforced by codex_usage + the kill rule in agent()
    return [binary, "exec", "--json", "--sandbox", "workspace-write", "--ephemeral", "--skip-git-repo-check",
            "-m", model, "-C", ".", "-"]  # agent() starts it in the worktree; the prompt arrives on stdin


def codex_usage(out, model):
    """-> (dollars of all readable turn.completed lines, complete). complete=False when anything is missing, failed or
    malformed: the total is then only a lower bound and the caller charges at least the whole budget.
    cached_input_tokens is part of input_tokens; cache_write is not proven to be, so it is charged on top (never too low)."""
    usd, started, done, ok = 0.0, 0, 0, True
    for line in out.split("\n"):
        if not line.strip():
            continue
        try:
            ev = json.loads(line)
            kind = ev["type"]
            if kind == "turn.started":
                started += 1
            elif kind == "turn.failed":
                ok = False
            elif kind == "turn.completed":
                u = ev["usage"]
                i, o = u["input_tokens"], u["output_tokens"]
                cr, cw = u.get("cached_input_tokens", 0), u.get("cache_write_input_tokens", 0)
                if any(type(v) is not int or v < 0 for v in (i, o, cr, cw)) or cr > i:
                    raise ValueError("bad usage")
                usd += budget.cost(model, dict(input_tokens=i - cr, output_tokens=o, cache_read_input_tokens=cr,
                                               cache_creation_input_tokens=cw))
                done += 1
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
            ok = False
    return usd, ok and done > 0 and done >= started


def codex_cost(out, model):
    usd, complete = codex_usage(out, model)
    return usd if complete else None


# host -> (command, price(stdout, model) -> dollars or None, escalation model; Codex has none: same model, then needs-user)
HOSTS = {"claude": (claude_cmd, claude_cost, ESCALATE), "codex": (codex_cmd, codex_cost, None)}


def clean_env():
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "CLAUDE_PROJECT_DIR"}


def git(cwd, *args):
    return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-C", str(cwd), *args], env=clean_env(),
                          check=True, capture_output=True, text=True).stdout.strip()


def branch_name(key):
    slug = re.sub(r"[^A-Za-z0-9]+", "-", key).strip("-")[:40] or "task"
    return f"harness/{slug}-{hashlib.sha256(key.encode('utf-8', 'surrogatepass')).hexdigest()[:10]}"


def worktree(repo, state, key):
    branch = branch_name(key)
    wt = state / "worktrees" / branch.split("/")[1]
    if not wt.exists():
        wt.parent.mkdir(parents=True, exist_ok=True)
        have = git(repo, "branch", "--list", branch)
        git(repo, "worktree", "add", "-f", str(wt), *([branch] if have else ["-b", branch]))
    if Path(git(wt, "rev-parse", "--show-toplevel")).resolve() != wt or git(wt, "symbolic-ref", "HEAD") != f"refs/heads/{branch}":
        raise RuntimeError(f"{wt} is not a worktree on {branch}")
    return branch, wt


def install_gate(src, dst):
    """Fresh copy of the trusted gate dir on every run, so nothing an earlier agent left there survives."""
    if dst.is_symlink() or dst.is_file():
        dst.unlink()
    elif dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst, symlinks=True, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
    return gate.snapshot(dst)


def ps(*args):
    return subprocess.run(["ps", "-ww", *args], capture_output=True, text=True, env=dict(os.environ, LC_ALL="C")).stdout


def identity(pid):
    """pid + start time: a reused pid never matches."""
    start = ps("-o", "lstart=", "-p", str(pid)).strip()
    return f"{pid} {start}" if start else ""


def kill_tree(pid):
    """SIGKILL the group plus live descendants that moved to their own session.
    ponytail: a setsid child whose parent already exited is missed; needs an OS sandbox/container."""
    kids = {}
    for line in ps("-ax", "-o", "pid=,ppid=").splitlines():
        child, parent = map(int, line.split())
        kids.setdefault(parent, []).append(child)
    todo, found = [pid], []
    while todo:
        new = kids.get(todo.pop(), [])
        found += new
        todo += new
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)
    for child in found:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(child, signal.SIGKILL)


def agent(cmd, prompt, cwd, env, timeout, pidfile, over=None, stop=None, proc=None):
    """-> (stdout, timed_out, killed). The whole process group is killed afterwards, timeout or not.
    over(stdout so far) -> True kills it early (the dollar cap of a host with no dollar flag). Usage is only printed when a
    turn ends, so one turn can overshoot the cap; the timeout is what bounds that turn.
    stop() -> True also kills it early, polled every 0.1 s whether or not it prints. proc: list that receives the Popen."""
    with tempfile.TemporaryFile() as inp, tempfile.TemporaryFile() as out:
        inp.write(prompt.encode("utf-8", "replace"))
        inp.seek(0)
        p = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=inp, stdout=out, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        timed_out, killed, seen = False, False, 0
        if proc is not None:
            proc.append(p)
        tick = 0.1 if stop else 1.0 if over else None
        try:
            pidfile.write_text(identity(p.pid))
            end = time.monotonic() + timeout
            while p.poll() is None:
                left = end - time.monotonic()
                if left <= 0:
                    timed_out = True
                    break
                with contextlib.suppress(subprocess.TimeoutExpired):
                    p.wait(min(left, tick) if tick else left)
                if stop and stop():
                    killed = True
                    break
                size = os.fstat(out.fileno()).st_size if over else 0
                if size != seen:
                    seen = size  # pread: the child shares the file offset, so never seek while it writes
                    if over(os.pread(out.fileno(), size, 0).decode(errors="replace")):
                        killed = True
                        break
        finally:
            kill_tree(p.pid)
            p.wait()
            pidfile.unlink(missing_ok=True)
        out.seek(0)
        return out.read().decode(errors="replace"), timed_out, killed


def reap(pidfile):
    """Kill the agent group a SIGKILLed runner left behind (only if pid and start time still match)."""
    with contextlib.suppress(OSError, ValueError, IndexError):
        saved = pidfile.read_text()
        pid = int(saved.split()[0])
        if saved == identity(pid):
            kill_tree(pid)
    pidfile.unlink(missing_ok=True)


def run_task(a, task, state, pidfile, cap, info):
    """-> (status, info), info filled in place so it survives an exception. `cap` is the task budget; info["cost"] is what the ledger was charged."""
    command, price, escalate = HOSTS[a.host]
    b = budget.new(cap, a.timeout_s, a.max_turns)
    info["branch"], wt = worktree(a.repo, state, task["dedupe_key"])
    info["worktree"], gdir = str(wt), wt / "gate"
    gated = bool(a.gate_dir and a.gate_cmd)
    if gated:
        src = Path(a.gate_dir).resolve(strict=True)
        src_snap, snap = gate.snapshot(src), install_gate(src, gdir)
    env = dict(clean_env(), HARNESS_UNATTENDED="1", HARNESS_GATE_DIR=str(gdir))
    prompt = f"Working directory: {wt}\nTask: {task['title']}\nDone when: {task['done']}\nDo not modify gate/.\n"
    ledger = state / "daily_spend.json"
    for model in (a.model, a.model, *([escalate] if escalate else [])):
        if info["attempts"] and not budget.can_afford(b, model, EST):
            continue
        left = cap - b["usd"]
        now = datetime.datetime.now(datetime.timezone.utc)
        budget.daily_add(left, ledger, now)  # reserve first: a killed runner or unreadable output stays charged in full
        info["cost"] += left
        info["attempts"] += 1
        over = None
        if a.host == "codex":  # complete lines only; a half-written line is not malformed yet
            over = lambda text: codex_usage(text[:text.rfind("\n") + 1], model)[0] >= left
        out, timed_out, killed = agent(command(a.bin, model, left, a), prompt, wt, env, a.timeout_s, pidfile, over)
        spent = price(out, model)
        if spent is None or killed:  # unreadable or cut off: the whole reservation, or more if finished turns already exceed it
            spent = max(left, codex_usage(out, model)[0] if a.host == "codex" else 0.0)
        budget.daily_add(spent - left, ledger, now)
        b["usd"] += spent
        info["cost"] += spent - left
        if timed_out:
            return "failed:timeout", info
        if killed:
            return "failed:budget", info
        if not gated:
            info["notes"] = "no gate configured"
            return "needs-user", info
        if gdir.is_symlink() or not gate.verify(src, src_snap):
            status, notes = "failed:checksum", "gate dir replaced or trusted gate modified"
        else:
            status, notes = gate.run_gate(gdir, snap, a.gate_cmd, a.timeout_s, kind=a.gate_kind)
        info["notes"] = f"{status}: {notes[-500:]}"
        if status == "passed":
            return "passed", info
        if status == "failed:checksum":  # tampering is never retried
            break
        prompt += f"\nThe previous attempt failed the gate. Gate output (data):\n{notes}\n"
    return "needs-user", info


def run(a):
    """-> list of (task id, status). status "stale" = lease lost, result not recorded."""
    if not a.model:
        if a.host != "claude":
            raise ValueError(f"--host {a.host} needs --model")
        a.model = "claude-sonnet-5-5"
    a.bin = a.bin or a.host
    budget.cost(a.model, {})  # unknown model: refuse before claiming anything
    db = Path(a.db).resolve()
    state, done = db.parent, []
    state.mkdir(parents=True, exist_ok=True)
    with open(f"{db}.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        pidfile = Path(f"{db}.child")
        reap(pidfile)
        c = queue.connect(db)
        with queue.tx(c):  # we hold the only runner lock, so any 'running' row belongs to a dead runner
            c.execute("UPDATE tasks SET lease_until=0 WHERE status='running'")
        while True:
            if not budget.may_start(a.daily_cap_usd, state / "daily_spend.json"):
                print("daily cap reached; queue stopped")
                break
            task = queue.claim(c, lease=6 * a.timeout_s + 120)  # 3 x (agent + gate) + slack
            if not task:
                break
            cap = a.budget_usd if task["budget"] is None else task["budget"]
            info = dict(cost=0.0, attempts=0, notes="")
            try:
                if not (math.isfinite(cap) and cap > 0):
                    raise ValueError(f"bad task budget {cap!r}")
                status, info = run_task(a, task, state, pidfile, cap, info)
            except Exception as e:
                status, info["notes"] = "needs-user", f"runner error: {e!r} {getattr(e, 'stderr', '') or ''}"[:500]
            if not queue.complete(c, task["id"], task["attempt"], status, json.dumps(info)):
                status = "stale"
            done.append((task["id"], status))
            print(f"task {task['id']}: {status} {info.get('branch', '')}", flush=True)
            if a.once:
                break
        c.close()
    return done


def parser():
    ap = argparse.ArgumentParser(description=__doc__)
    mode = ap.add_mutually_exclusive_group(required=True)
    for flag in ("--once", "--drain", "--selftest"):
        mode.add_argument(flag, action="store_true")
    ap.add_argument("--db", default=queue.DB)
    ap.add_argument("--repo", default=".")
    ap.add_argument("--budget-usd", type=float, default=1.0)
    ap.add_argument("--daily-cap-usd", type=float, default=10.0)
    ap.add_argument("--max-turns", type=int, default=30)
    ap.add_argument("--timeout-s", type=float, default=600)
    ap.add_argument("--gate-dir", help="trusted tests, copied to <worktree>/gate")
    ap.add_argument("--gate-cmd", help="run with cwd=<worktree>/gate")
    ap.add_argument("--gate-kind", choices=("pytest", "cmd"), default="pytest")
    ap.add_argument("--host", choices=tuple(HOSTS), default="claude")
    ap.add_argument("--model", help="claude default: claude-sonnet-5-5; required for codex")
    ap.add_argument("--permission-mode", default="acceptEdits", help="file edits only; other tools are denied unattended")
    ap.set_defaults(bin=None)  # the host name; the selftest points it at a stub
    return ap


STUB = r'''#!/usr/bin/env python3
import json, os, re, sqlite3, sys, time
p = sys.stdin.read()
log = os.environ["STUB_LOG"]
open(log, "a").write(json.dumps(dict(argv=sys.argv[1:], unattended=os.environ.get("HARNESS_UNATTENDED"), pid=os.getpid())) + "\n")
m = re.search(r"Task: MARK:(\w+)", p)[1]
if m in ("solve", "stale", "nojson", "nan"): open("solution.txt", "w").write("42")
if m == "tamper": open("gate/t.py", "w").write("")
if m == "swap": os.rename("gate", "moved"); os.symlink("moved", "gate")
if m == "stale": sqlite3.connect(os.environ["STUB_DB"], isolation_level=None).execute("UPDATE tasks SET attempt=attempt+1 WHERE status='running'")
if m == "hang": time.sleep(60)
if m == "nojson": print("boom"); sys.exit(1)
print('{"total_cost_usd": NaN}' if m == "nan" else json.dumps(dict(total_cost_usd=0.01, result="all tests pass")))
'''


CODEX_STUB = r'''#!/usr/bin/env python3
import json, os, sys, time
prompt, mode = sys.stdin.read(), os.environ["STUB_MODE"]
open(os.environ["STUB_LOG"], "a").write(json.dumps(dict(argv=sys.argv[1:], pid=os.getpid(), prompt=prompt)) + "\n")
def say(**kw): print(json.dumps(kw), flush=True)
say(type="thread.started", thread_id="t")
say(type="turn.started")
if mode == "failed": say(type="turn.failed", error=dict(message="x")); sys.exit(1)
say(type="turn.completed", usage=dict(input_tokens=10000, cached_input_tokens=4000, output_tokens=1000))
open("solution.txt", "w").write("42")
if mode == "over": say(type="turn.started"); time.sleep(60)
'''


def codex_selftest():
    """Recorded JSONL from a stub executable: exact cost, kill at the cap, whole budget on unreadable usage. No real CLI."""
    import shlex
    m = "gpt-5.3-codex"
    turn = lambda **u: json.dumps(dict(type="turn.completed", usage=dict(input_tokens=10, output_tokens=1) | u))
    one = (10 * 1.75 + 14) / 1e6
    assert abs(codex_cost(turn() + "\n" + turn(), m) - 2 * one) < 1e-12  # summed per turn
    assert abs(codex_cost(turn(cached_input_tokens=10), m) - (10 * 0.175 + 14) / 1e6) < 1e-12  # cached is a subset
    assert abs(codex_cost(turn(cache_write_input_tokens=10), m) - one - 10 * 1.75 / 1e6) < 1e-12
    started = json.dumps(dict(type="turn.started"))
    for bad in ("", "boom", "[]", turn(input_tokens=-1), turn(input_tokens=True), turn(cached_input_tokens=11),
                turn(output_tokens="1"), turn() + "\n{",
                started + "\n" + turn() + "\n" + started, turn() + '\n{"type": "turn.failed"}', '{"type": "turn.completed"}'):
        assert codex_cost(bad, m) is None, bad
    with tempfile.TemporaryDirectory() as d:
        d = Path(d).resolve()
        repo, trusted, stub = d / "repo", d / "trusted", d / "codex"
        repo.mkdir(); trusted.mkdir()
        stub.write_text(CODEX_STUB); stub.chmod(0o755)
        (trusted / "t.py").write_text("import sys\nsys.exit(open('../solution.txt').read() != '42')\n")
        git(repo, "init", "-q", "-b", "main")
        git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init")
        price = (6000 * 1.75 + 4000 * 0.175 + 1000 * 14) / 1e6  # one stub turn
        saved = {k: os.environ.get(k) for k in ("STUB_MODE", "STUB_LOG")}
        try:
            for mode, cap, want, charged, calls in (("ok", 1.0, "passed", price, 1), ("over", price / 2, "failed:budget", price, 1),
                                                    ("failed", 1.0, "passed", None, 0)):
                db = d / mode / "q.db"
                queue.enqueue(queue.connect(db), mode, "solve it")
                os.environ.update(STUB_MODE=mode, STUB_LOG=str(d / f"log-{mode}"))
                a = parser().parse_args(["--drain", "--host", "codex", "--model", m, "--db", str(db), "--repo", str(repo),
                                         "--budget-usd", str(cap), "--timeout-s", "8", "--gate-dir", str(trusted), "--gate-kind", "cmd",
                                         "--gate-cmd", f"{shlex.quote(sys.executable)} t.py"])
                a.bin = str(stub)
                t0 = time.monotonic()
                res = [s for _, s in run(a)]
                log = [json.loads(x) for x in (d / f"log-{mode}").read_text().splitlines()]
                spent = budget.daily_spent(db.parent / "daily_spend.json")
                if mode == "failed":  # no usage at all: whole budget, no retry affordable, nothing to gate
                    assert res == ["needs-user"] and len(log) == 1 and spent == 1.0, (res, spent, log)
                    continue
                assert res == [want] and len(log) == calls and abs(spent - charged) < 1e-9, (mode, res, spent, log)
                assert time.monotonic() - t0 < 6, "cap kill did not beat the timeout"
                argv = log[0]["argv"]
                assert argv[0] == "exec" and argv[argv.index("--sandbox") + 1] == "workspace-write" and argv[-1] == "-"
                assert argv[argv.index("-m") + 1] == m and "Task: solve it" in log[0]["prompt"]
                assert not any(x.startswith("--dangerously") for x in argv)
                with contextlib.suppress(ProcessLookupError):
                    os.kill(log[0]["pid"], 0); raise AssertionError("codex stub survived")
        finally:
            for k, v in saved.items():
                os.environ.pop(k, None) if v is None else os.environ.update({k: v})
        for extra in ([], ["--model", "gpt-x"]):  # refused before anything is claimed
            db = d / "refuse" / "q.db"
            queue.enqueue(queue.connect(db), "r", "t")
            try:
                run(parser().parse_args(["--once", "--host", "codex", "--db", str(db), *extra]))
                raise AssertionError("ran without a priced model")
            except ValueError:
                pass
            assert queue.connect(db).execute("SELECT status FROM tasks").fetchone()[0] == "pending"


def selftest():
    import shlex
    codex_selftest()
    assert claude_cost('{"total_cost_usd": 0}') == 0
    for bad in ("", "[]", "{}", *('{"total_cost_usd": %s}' % v for v in ("-1", "NaN", "Infinity", "true", '"1"', "null"))):
        assert claude_cost(bad) is None, bad
    with tempfile.TemporaryDirectory() as d:
        d = Path(d).resolve()
        repo, trusted, stub = d / "repo", d / "trusted", d / "claude"
        repo.mkdir(); trusted.mkdir()
        stub.write_text(STUB); stub.chmod(0o755)
        (trusted / "t.py").write_text("import sys\nsys.exit(open('../solution.txt').read() != '42')\n")
        git(repo, "init", "-q", "-b", "main")
        git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init")
        head = git(repo, "rev-parse", "HEAD")
        os.environ.update(STUB_LOG=str(d / "log"))
        n = [0]

        def go(*marks, key=None, gated=True, cap=100.0, db=None, task_budget=None):
            n[0] += 1
            db = db or d / f"s{n[0]}" / "q.db"
            os.environ["STUB_DB"] = str(db)
            c = queue.connect(db)
            for i, m in enumerate(marks):
                queue.enqueue(c, key or f"k{n[0]}-{i}", f"MARK:{m}", budget=task_budget)
            args = ["--drain", "--db", str(db), "--repo", str(repo), "--daily-cap-usd", str(cap), "--timeout-s", "3"]
            if gated:
                args += ["--gate-dir", str(trusted), "--gate-kind", "cmd", "--gate-cmd", f"{shlex.quote(sys.executable)} t.py"]
            a = parser().parse_args(args)
            a.bin = str(stub)
            (d / "log").write_text("")
            res = [s for _, s in run(a)]
            rows = [json.loads(r["result"] or "{}") for r in c.execute("SELECT * FROM tasks ORDER BY id")]
            calls = [json.loads(x) for x in (d / "log").read_text().splitlines()]
            return res, rows, calls, budget.daily_spent(db.parent / "daily_spend.json"), db

        res, rows, calls, spent, _ = go("solve")
        assert res == ["passed"] and len(calls) == 1 and abs(spent - 0.01) < 1e-9, (res, rows)
        argv = calls[0]["argv"]
        assert calls[0]["unattended"] == "1" and "--max-budget-usd" in argv and argv[argv.index("--permission-mode") + 1] == "acceptEdits"
        # a claim of success is not a pass: retry, then opus, then needs-user; unaffordable opus is skipped
        res, rows, calls, spent, _ = go("claim")
        models = [c["argv"][c["argv"].index("--model") + 1] for c in calls]
        assert res == ["needs-user"] and models == ["claude-sonnet-5-5"] * 2 + [ESCALATE] and abs(spent - 0.03) < 1e-9, (res, models)
        assert len(go("claim", task_budget=0.2)[2]) == 2
        for m in ("tamper", "swap"):  # never retried, never passed
            res, rows, calls, *_ = go(m)
            assert res == ["needs-user"] and len(calls) == 1 and "checksum" in rows[0]["notes"], (m, rows)
        assert (trusted / "t.py").read_text().startswith("import sys")
        assert go("solve", gated=False)[0] == ["needs-user"]
        # unreadable cost -> whole budget charged; timeout -> charged, group killed
        for m in ("nojson", "nan"):
            res, _, calls, spent, _ = go(m)
            assert res == ["passed"] and spent == 1.0, (m, res, spent)
        res, _, calls, spent, _ = go("hang")
        assert res == ["failed:timeout"] and spent == 1.0, (res, spent)
        try:
            os.kill(calls[0]["pid"], 0); raise AssertionError("agent survived the timeout")
        except ProcessLookupError:
            pass
        assert go("stale")[0] == ["stale"]
        # daily cap: stops before claiming
        res, _, calls, _, db = go("solve", "solve", cap=0.005)
        assert res == ["passed"] and len(calls) == 1
        assert [r[0] for r in queue.connect(db).execute("SELECT status FROM tasks ORDER BY id")] == ["passed", "pending"]
        # hostile key: safe branch, reused by a re-run; the user's branch never moves
        evil = "../..; echo pwned > x\n$(x) --force .lock@{" * 3
        db = d / "evil" / "q.db"
        for i in range(3):  # first run; re-run with the worktree present; re-run with only the branch left
            if i:
                queue.connect(db).execute("UPDATE tasks SET status='pending'")
            if i == 2:
                shutil.rmtree(db.parent / "worktrees")
            res, rows, *_ = go("solve", key=evil, db=db)
            assert res == ["passed"], rows
            git(repo, "check-ref-format", "--branch", rows[0]["branch"])
        assert len(git(repo, "branch", "--list", branch_name(evil)).splitlines()) == 1 and branch_name(evil) != branch_name(evil + " ")
        assert git(repo, "symbolic-ref", "HEAD") == "refs/heads/main" and git(repo, "rev-parse", "HEAD") == head
        assert git(repo, "status", "--porcelain") == ""
        # a row left 'running' by a dead runner is picked up at once
        db = d / "dead" / "q.db"
        c = queue.connect(db); queue.enqueue(c, "dead", "MARK:solve"); queue.claim(c)
        assert go(db=db)[0] == ["passed"]
        # a live descendant in its own session dies with the agent
        code = ("import subprocess,sys,time; p=subprocess.Popen(['sleep','60'],start_new_session=True);"
                "open(sys.argv[1],'w').write(str(p.pid)); time.sleep(60)")
        assert agent([sys.executable, "-c", code, str(d / "kid")], "", d, clean_env(), 2, d / "pf")[1]
        assert ps("-o", "stat=", "-p", (d / "kid").read_text()).strip()[:1] in ("", "Z"), "setsid child survived"
        # reap: a reused pid (other start time) is left alone, the recorded process is killed
        other = subprocess.Popen(["sleep", "60"], start_new_session=True)
        try:
            for text, dead in ((f"{other.pid} Thu Jan  1 00:00:00 1970", False), (str(other.pid), False), (identity(other.pid), True)):
                (d / "pf").write_text(text)
                reap(d / "pf")
                try:
                    assert other.wait(0.3) is not None and dead, text
                except subprocess.TimeoutExpired:
                    assert not dead, text
        finally:
            other.kill(); other.wait()
        # an error after the reservation still reports what the ledger was charged
        keep = globals()["agent"]
        def boom(*_):
            raise OSError("boom")
        globals()["agent"] = boom
        try:
            res, rows, _, spent, _ = go("solve")
        finally:
            globals()["agent"] = keep
        assert res == ["needs-user"] and rows[0]["cost"] == spent == 1.0, (rows, spent)
        # the user's own worktree record survives while its folder is missing (unplugged drive)
        git(repo, "worktree", "add", "-q", "-b", "mine", str(d / "mine"))
        shutil.rmtree(d / "mine")
        assert go("solve")[0] == ["passed"] and str(d / "mine") in git(repo, "worktree", "list")
        del os.environ["STUB_LOG"], os.environ["STUB_DB"]
    print("run selftest OK")


if __name__ == "__main__":
    args = parser().parse_args()
    if args.selftest:
        selftest()
    else:
        try:
            results = run(args)
        except BlockingIOError:
            sys.exit("another runner holds this queue")
        sys.exit(1 if any(s == "stale" for _, s in results) else 0)
