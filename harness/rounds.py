"""Feedback rounds state machine (Q6, spec s3-plugin-spec.md 4). Stdlib only, zero API calls.
usage: python3 harness/rounds.py start --session-id S --criteria N [--restart] | grade --session-id S --scores 4,5,3 --blocking 0
       | answer --session-id S --choice good|revise | status --session-id S | end --session-id S | --selftest
One file per session, <sha256(id)>.rounds in the harness state dir (the gate baseline is a different file). Exit 2 = refused,
nothing changed. HONEST CEILING: `answer` trusts the caller (Codex asks in plain text, so no hook can prove a question was
asked), and an agent with Bash can edit or delete the state file."""
import argparse, contextlib, fcntl, hashlib, json, os, re, sys

if not __package__:  # plain script: harness/queue.py must not shadow the stdlib
    sys.path[0] = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

MAX_ROUNDS, MAX_CRITERIA = 3, 20


def unattended():
    return os.environ.get("HARNESS_UNATTENDED") == "1"


def _path(sid, sdir=None):
    d = sdir or os.environ.get("HARNESS_STATE_DIR") or os.path.expanduser("~/.local/state/agent-harness")
    return os.path.join(d, hashlib.sha256(str(sid).encode()).hexdigest() + ".rounds")


@contextlib.contextmanager
def _locked(p):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p + ".lock", "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        yield


def _load(p):
    """-> state, or None when no loop was ever opened. ValueError on anything unreadable: never treated as a fresh session."""
    try:
        with open(p, encoding="utf-8") as f:
            st = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise ValueError(f"corrupt rounds state {p} ({type(e).__name__}); not starting over") from None
    types = {"criteria": int, "round": int, "phase": str, "asked": bool, "blocking": int, "reason": str}
    if not (isinstance(st, dict) and all(type(st.get(k)) is t for k, t in types.items())
            and st["phase"] in ("build", "graded", "done") and 1 <= st["round"] <= MAX_ROUNDS):
        raise ValueError(f"corrupt rounds state {p}; not starting over")
    return st


def _save(p, st):
    with open(p + ".tmp", "w") as f:
        json.dump(st, f)
    os.replace(p + ".tmp", p)


def _out(st, **extra):
    done = st["phase"] == "done"
    return {"round": st["round"], "decision": "stop" if done else "continue", "reason": st["reason"],
            "blocking": st["blocking"], "needs_user": done and st["reason"] == "cap" and st["blocking"] > 0, **extra}


def _need_open(st):
    if st is None:
        raise ValueError("no rounds loop open: run `start` first")
    if st["phase"] == "done":
        raise ValueError(f"the loop already stopped ({st['reason']}, round {st['round']}): no more rounds")


def _grade(st, scores, blocking):
    _need_open(st)
    if not re.fullmatch(r"[1-5](,[1-5])*", scores) or len(scores.split(",")) != st["criteria"]:
        raise ValueError(f"--scores needs exactly {st['criteria']} integers 1-5 separated by commas, got {scores!r}")
    if not re.fullmatch(r"[0-9]{1,6}", blocking):
        raise ValueError(f"--blocking must be a count >= 0, got {blocking!r}")
    if st["phase"] == "graded":
        if not unattended():
            raise ValueError(f"round {st['round']} is already graded: record the user's reply with `answer` first")
        st["round"] += 1  # unattended has no answer step; a graded round is always < MAX_ROUNDS
    st.update(phase="graded", asked=False, blocking=int(blocking))
    low = min(map(int, scores.split(","))) < 4
    if not low and not st["blocking"]:
        st.update(phase="done", reason="pass")
    elif st["round"] >= MAX_ROUNDS:
        st.update(phase="done", reason="cap")
    else:
        st["reason"] = "scores below 4" if low else "blocking findings"
    return _out(st, ask=st["phase"] != "done" and not unattended())


def _answer(st, choice):
    _need_open(st)
    if unattended():
        raise ValueError("unattended: there is no user to answer; revise and run `grade`")
    if st["phase"] != "graded":
        raise ValueError(f"round {st['round']} is not graded yet: run `grade` before `answer`")
    if choice == "good":
        st.update(phase="done", reason="user-good")  # the user decides; any open blocking finding is still reported
    else:
        st.update(phase="build", round=st["round"] + 1, asked=False, reason="user asked to revise")
    return _out(st)


def run(a, sdir=None):
    """-> dict to print. ValueError = refused; the file is only written after a successful transition."""
    if not a.session_id or "$" in a.session_id:
        raise ValueError("--session-id is empty or an unexpanded variable")
    p = _path(a.session_id, sdir)
    with _locked(p):
        st = _load(p)
        if a.cmd == "status":
            return st or {"phase": "none"}
        if a.cmd == "start":
            if not 1 <= a.criteria <= MAX_CRITERIA:
                raise ValueError(f"--criteria must be 1-{MAX_CRITERIA}")
            if st and st["phase"] != "done" and not a.restart:
                raise ValueError(f"a loop is already open (round {st['round']}): finish it, or use --restart if the user asked")
            st = {"criteria": a.criteria, "round": 1, "phase": "build", "asked": False, "blocking": 0, "reason": "started"}
            out = _out(st)
        elif a.cmd == "grade":
            out = _grade(st, a.scores, a.blocking)
        elif a.cmd == "answer":
            out = _answer(st, a.choice)
        else:  # end
            _need_open(st)
            st.update(phase="done", reason="abandoned")
            out = _out(st)
        _save(p, st)
        return out


def _batch_problem(args):
    qs = args.get("questions") if isinstance(args, dict) else None
    if not isinstance(qs, list) or not 1 <= len(qs) <= 4:
        return "send 1-4 questions"
    labels = []
    for q in qs:
        opts = q.get("options") if isinstance(q, dict) else None
        if not isinstance(opts, list) or not 2 <= len(opts) <= 4:
            return "every question needs 2-4 options"
        labels += [str(o.get("label", "")) for o in opts if isinstance(o, dict)]
    if not any(x.strip().lower().startswith("good as is") for x in labels):
        return 'one option must be labelled "Good as is"'
    return None


def ask_denial(sid, args, sdir=None):
    """PreToolUse(AskUserQuestion): -> why it is denied, else None (and the round's one batch is spent).
    No loop, a stopped loop or an unreadable file never blocks an ordinary question."""
    if unattended():
        return "Unattended run: nobody can answer. Decide from the task and the grader's findings, and note the assumption."
    if not sid:
        return None
    p = _path(sid, sdir)
    if not os.path.exists(p):
        return None
    with _locked(p):
        try:
            st = _load(p)
        except ValueError:
            return None
        if st is None or st["phase"] == "done":
            return None
        hint = " (If the user dropped this work, run rounds.py `end`.)"
        if st["phase"] == "build":
            return f"Feedback round {st['round']} is not graded yet: spawn lowgear:grader and run rounds.py `grade`, then ask." + hint
        if st["asked"]:
            return f"Feedback round {st['round']} already had its one question batch: run rounds.py `answer`." + hint
        bad = _batch_problem(args)
        if bad:
            return f"Feedback-round batch refused: {bad}."
        st["asked"] = True
        _save(p, st)
    return None


def main(argv):
    if "--selftest" in argv:
        selftest()
        return 0
    ap = argparse.ArgumentParser(prog="rounds.py", allow_abbrev=False)
    sp = ap.add_subparsers(dest="cmd", required=True)
    ps = {n: sp.add_parser(n, allow_abbrev=False) for n in ("start", "grade", "answer", "status", "end")}
    for p in ps.values():
        p.add_argument("--session-id", required=True)
    ps["start"].add_argument("--criteria", type=int, required=True)
    ps["start"].add_argument("--restart", action="store_true")
    ps["grade"].add_argument("--scores", required=True)
    ps["grade"].add_argument("--blocking", required=True)
    ps["answer"].add_argument("--choice", choices=("good", "revise"), required=True)
    try:
        print(json.dumps(run(ap.parse_args(argv))))
    except (ValueError, OSError) as e:
        print(f"rounds: {e}", file=sys.stderr)
        return 2
    return 0


def selftest():
    import shutil, tempfile
    tmp = tempfile.mkdtemp()
    saved = dict(os.environ)
    try:
        _selftest(tmp)
    finally:
        os.environ.clear()
        os.environ.update(saved)
        shutil.rmtree(tmp, ignore_errors=True)
    assert not os.path.exists(tmp)
    print("rounds selftest OK")


def _selftest(tmp):
    import subprocess
    os.environ.pop("HARNESS_UNATTENDED", None)
    os.environ["HARNESS_STATE_DIR"] = tmp
    env = dict(os.environ)

    def cli(*a, sid="s", code=0, **extra):
        r = subprocess.run([sys.executable, os.path.abspath(__file__), a[0], "--session-id", sid, *a[1:]], capture_output=True,
                           text=True, env={**env, **extra}, timeout=20)
        assert r.returncode == code and (code == 0 or r.stderr), (a, r.returncode, r.stdout, r.stderr)
        return json.loads(r.stdout) if code == 0 else None

    def refused(*a, sid="s", **extra):  # exit 2 and the file is byte-identical
        read = lambda: open(_path(sid), "rb").read() if os.path.exists(_path(sid)) else None
        before = read()
        cli(*a, sid=sid, code=2, **extra)
        assert read() == before, a

    grade = lambda s="4,5,3", b="0": ("grade", "--scores", s, "--blocking", b)
    good, revise = ("answer", "--choice", "good"), ("answer", "--choice", "revise")
    refused(*grade()); refused(*good)  # no loop open
    cli("start", "--criteria", "3")
    refused(*revise); refused("start", "--criteria", "3")
    for s in ("4,5", "4,5,3,3", "0,5,5", "6,5,5", "4.0,5,5", " 4,5,5", "+4,5,5", "4,5,5,", "a,b,c", ""):
        refused(*grade(s))
    for b in ("-1", "1.5", "x", ""):
        refused("grade", "--scores", "4,4,4", f"--blocking={b}")
    assert cli(*grade()) == dict(round=1, decision="continue", reason="scores below 4", blocking=0, needs_user=False, ask=True)
    refused(*grade("5,5,5"))  # attended: answer first
    assert cli(*revise)["round"] == 2
    r = cli(*grade("5,5,5", "2"))  # blocking finding with every score >= 4 does not stop
    assert r["decision"] == "continue" and r["reason"] == "blocking findings" and r["ask"]
    cli(*revise)
    r = cli(*grade("5,5,5", "1"))
    assert (r["round"], r["decision"], r["reason"], r["needs_user"], r["ask"]) == (3, "stop", "cap", True, False), r
    for a in (grade(), good, revise, ("end",)):
        refused(*a)
    cli("start", "--criteria", "1")  # a stopped loop may be followed by a new one
    assert cli("start", "--criteria", "1", "--restart")["round"] == 1
    cli(*grade("2", "1"))
    r = cli(*good)  # the user decides; the open finding is still reported
    assert (r["decision"], r["reason"], r["blocking"]) == ("stop", "user-good", 1)
    # unattended: no answer, the next grade advances, cap without findings needs no user
    u = dict(sid="u", HARNESS_UNATTENDED="1")
    cli("start", "--criteria", "1", **u)
    for n in (1, 2, 3):
        r = cli(*grade("3"), **u)
        assert r["round"] == n and not r["ask"]
        refused(*good, **u)
    assert (r["decision"], r["reason"], r["needs_user"]) == ("stop", "cap", False)
    refused(*grade("5"), **u)
    # corrupt state is never a fresh loop; bad ids refused
    for bad in ("{", "[]", '{"round": 1}', ""):
        open(_path("c"), "w").write(bad)
        for a in (("start", "--criteria", "1"), ("start", "--criteria", "1", "--restart"), grade("5"), ("status",), good):
            refused(*a, sid="c")
    refused("start", "--criteria", "1", sid="${CLAUDE_SESSION_ID}")
    refused("start", "--criteria", "0", sid="z")
    # hook decision
    q = {"questions": [{"question": "q", "options": [{"label": "Good as is"}, {"label": "b"}]}]}
    assert ask_denial("none", {}) is None and ask_denial("c", q) is None and ask_denial("u", {}) is None  # no/corrupt/stopped
    cli("start", "--criteria", "1", sid="h")
    assert "not graded" in ask_denial("h", q)
    cli(*grade("3"), sid="h")
    for bad in ({}, {"questions": []}, {"questions": q["questions"] * 5}, {"questions": [{"options": [{"label": "Good as is"}]}]},
                {"questions": [{"options": [{"label": "a"}, {"label": "b"}]}]}):
        assert "refused" in ask_denial("h", bad), bad  # and does not spend the batch
    assert ask_denial("h", q) is None and "already had" in ask_denial("h", q)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
