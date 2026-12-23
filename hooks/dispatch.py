#!/usr/bin/env python3
"""Single hook entry point (Claude Code and Codex). usage: dispatch.py <Event> < stdin JSON | dispatch.py --selftest
Exit 2 + stderr = deny/block (documented path).
Fail policy: security decisions fail CLOSED (gated write tool with unvalidatable input; Stop that cannot verify the gate);
everything else (junk stdin, unknown events, PostToolUse bookkeeping) fails OPEN, exit 0.
State and the gate baseline live OUTSIDE the plugin root and the project: $HARNESS_STATE_DIR or
~/.local/state/agent-harness/<sha256(session_id)>.json, flock-guarded. HONEST CEILING: a same-user agent with Bash can still
reach that dir and the gate dir (Bash detection in gate.allowed is best-effort). The real guarantee is the eval container
(hidden tests in a fresh container) plus gate.py's sha256 check, i.e. the risks listed at the top of harness/gate.py.
Gate dir = $HARNESS_GATE_DIR (else $CLAUDE_PROJECT_DIR/gate), fixed at baseline; never taken from the payload cwd."""
import contextlib, datetime, fcntl, hashlib, json, os, re, sys

ROOT = os.environ.get("CLAUDE_PLUGIN_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
MAX_CALLS = int(os.environ.get("HARNESS_MAX_TOOL_CALLS", "500"))
WINDOW, REPEAT = 10, 5


def _sdir():
    return os.environ.get("HARNESS_STATE_DIR") or os.path.expanduser("~/.local/state/agent-harness")


def _path(sdir, sid):
    return os.path.join(sdir, hashlib.sha256(str(sid or "none").encode()).hexdigest() + ".json")


def _load(p):
    try:
        st = json.load(open(p))
        return st if isinstance(st, dict) and "gate" in st else None  # no baseline = missing/corrupt
    except Exception:
        return None


def _save(p, st):
    with open(p + ".tmp", "w") as f:
        json.dump(st, f)
    os.replace(p + ".tmp", p)


def _tuples(snap):  # JSON turned ("link", target) into a list
    return {k: tuple(v) if isinstance(v, list) else v for k, v in snap.items()}


def _norm(x):
    if isinstance(x, str):
        return " ".join(x.split())
    if isinstance(x, dict):
        return {k: _norm(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_norm(v) for v in x]
    return x


def _gate_dir():
    g = os.environ.get("HARNESS_GATE_DIR")
    if not g and os.environ.get("CLAUDE_PROJECT_DIR"):
        g = os.path.join(os.environ["CLAUDE_PROJECT_DIR"], "gate")
    return os.path.abspath(g) if g else None


def _baseline():
    from harness import gate
    gd, snap = _gate_dir(), None
    if gd and os.path.isdir(gd):  # gate absent now = "no gate", a later-created one is never trusted
        try:
            snap = gate.snapshot(gd)
        except Exception:
            snap = "ERR"
    return {"gate": gd, "snap": snap, "recent": [], "hist": [], "tool_calls": 0}


RESEARCHERS = ("researcher", "lowgear:researcher")  # plugin agents are namespaced <plugin>:<name>


def _brief(args):
    """-> (intent, prompt) for a researcher Agent call whose brief has an `intent: <label>` line, else None."""
    if isinstance(args, dict) and args.get("subagent_type") in RESEARCHERS and isinstance(args.get("prompt"), str):
        m = re.search(r"^\s*intent:\s*([\w-]+)\s*$", args["prompt"], re.M)
        return (m.group(1), args["prompt"]) if m else None
    return None


def _model(args, r=None):
    """Model the researcher runs/ran as: the Agent call's `model` override, else its definition's model. With a tool_response,
    a non-empty modelsUsed must name ONLY that model (mixed runs are not cached). None = unknown -> never looked up or stored."""
    from harness import cache
    m = args.get("model") if isinstance(args.get("model"), str) and args.get("model") else cache.agent_model("researcher")
    used = [str(u).lower() for u in ((r or {}).get("modelsUsed") or [])]
    return m if m and (not used or all(m.lower() in u for u in used)) else None


def _cache_hit(name, args, st):
    """Deny-as-hit (HARNESS_CACHE_DENY_HIT=1, default OFF until Q14 shows re-spawn <= 10%): cache hit -> exit 2 with the cached
    answer on stderr. A sampled tier-2 hit (p) is NOT denied: the researcher runs and PostToolUse compares it with the cached
    answer and calls cache.record_label. Fails open."""
    try:
        b = _brief(args) if os.environ.get("HARNESS_CACHE_DENY_HIT") == "1" and name == "Agent" else None
        m = b and _model(args)
        if not m:
            return None
        from harness import cache
        r = cache.lookup(*b, model=m)
        if not r["hit"]:
            return None
        if r["verify"]:
            st.setdefault("verify", {})[hashlib.sha256(b[1].encode()).hexdigest()] = {"key": r["key"], "result": r["result"]}
            return None
        return f"Cache hit (tier {r['tier']}); use this result instead of spawning the researcher:\n{r['result']}"
    except Exception:
        return None


def _text(r):
    c = r.get("content")
    if isinstance(c, list):
        return "\n".join(x.get("text", "") for x in c if isinstance(x, dict))
    return next((r[k] for k in ("result", "text", "output") if isinstance(r.get(k), str)), "")


def _cache_post(d, st, r):
    """Store a successful researcher result (spec 1.2); settle a pending verification. Fails open."""
    try:
        b = _brief(d.get("tool_input"))
        ok = b and not r.get("is_error") and r.get("status", "completed") == "completed"
        if not ok:
            return
        from harness import cache
        res = _text(r)
        pend = st.get("verify", {}).pop(hashlib.sha256(b[1].encode()).hexdigest(), None)
        if pend and not cache.bad_result(res):
            # Stand-in may only RAISE theta (cosine < 0.7 or polarity differs = disagree); apparent agreement is parked for the
            # grader, whose explicit "agree" is the only thing that lowers theta.
            # ponytail: polarity lexicon on long answers flags many true agreements as "disagree" (theta drifts up, safe side)
            if cache.similar(res, [pend["result"]])[0] < 0.7 or not cache.compatible(res, pend["result"]):
                cache.record_label(pend["key"], "disagree")
            else:
                cache.needs_grader(pend["key"], res)
        m = _model(d["tool_input"], r)
        if m:  # unknown or mismatched model: never stored
            cache.store(b[0], b[1], res, model=m, status="ok")
    except Exception:
        pass


PATCH_HEAD = re.compile(r"\*\*\* (?:(?:Add|Update|Delete) File|Move to):(.*)")
# apply_patch in command position of a shell command (`grep apply_patch x` is not an invocation)
SHELL_PATCH = re.compile(r"(?:^|[;&|({\n]|\bthen\b|\bdo\b)\s*(?:[^\s;&|]*/)?apply_?patch\b")
CD = re.compile(r"(?:^|[\s;&|({\\'\"])(?:cd|pushd)\s+(\"[^\"\n]*\"|'[^'\n]*'|[^\s;&|<>]+)")


def _patch_denial(name, cmd, cwd, gd):
    """Codex edits: an apply_patch call, or `apply_patch <<EOF` inside Bash. -> reason if any path lands in the gate dir.
    Raises (the caller denies) on a patch with no readable path, or a relative path with nothing to resolve it against.
    ponytail: in Bash, a patch built from variables or run through another shell slips through; gate.verify is the guarantee."""
    from harness import gate
    if name == "Bash" and not (SHELL_PATCH.search(cmd or "") or "*** Begin Patch" in (cmd or "")):
        return None
    lines = [x.strip() for x in cmd.split("\n")]
    paths = [m.group(1).strip() for m in map(PATCH_HEAD.match, lines) if m]
    if "*** Begin Patch" not in lines or "*** End Patch" not in lines or not paths or not all(paths):
        raise ValueError("unparseable or path-less patch")
    bases = [cwd if isinstance(cwd, str) else ""]
    if name == "Bash":  # `cd x && apply_patch`: check against every directory the command passes through
        for m in CD.finditer(cmd.split("*** Begin Patch")[0]):
            t = m.group(1).strip("\"'")
            if t.startswith(("-", "~")) or "$" in t or "`" in t:
                raise ValueError("cannot follow cd before apply_patch")
            bases.append(os.path.join(bases[-1], t))
    for p in paths:
        for base in bases:
            full = os.path.join(base, p)
            if not os.path.isabs(full):
                raise ValueError("relative patch path with no absolute cwd")
            if gate._inside(full, gd):
                return f"apply_patch into gate dir denied: {p}"
    return None


def _pre(d, st):
    from harness import budget, gate
    name, args = d.get("tool_name", ""), d.get("tool_input")
    if name in gate.WRITE_TOOLS or name in ("Bash", "apply_patch"):  # fail closed from here on
        try:
            if not isinstance(args, dict):
                raise TypeError("tool_input is not an object")
            for k in ("file_path", "notebook_path", "path", "command"):
                if args.get(k) is not None and not isinstance(args[k], str):
                    raise TypeError(f"{k} is not a string")
            gd = st["gate"]
            if gd and os.path.isdir(gd):
                # relative paths are relative to the agent's cwd, not this hook process's cwd
                cwd, fixed = d.get("cwd"), dict(args)
                for k in ("file_path", "notebook_path", "path"):
                    if fixed.get(k) and not os.path.isabs(fixed[k]):
                        if not isinstance(cwd, str) or not os.path.isabs(cwd):
                            raise ValueError(f"relative {k} with no absolute cwd")
                        fixed[k] = os.path.join(cwd, fixed[k])
                ok, why = gate.allowed(name, fixed, gd)
                if not ok:
                    return 2, why
                if name in ("Bash", "apply_patch"):
                    why = _patch_denial(name, args.get("command"), cwd, gd)
                    if why:
                        return 2, why
        except Exception as e:
            return 2, f"{name} denied: cannot validate input ({type(e).__name__}: {e})"
    tid = d.get("tool_use_id")  # the gated tools match two hook entries (list + "*"): count each call once
    if isinstance(tid, str) and tid in st.setdefault("seen", []):
        return 0, ""
    if isinstance(tid, str):
        st["seen"] = (st["seen"] + [tid])[-50:]
    key = json.dumps([name, _norm(args)], sort_keys=True, default=str)
    b = budget.new(1e9, 1e9, 10**9)
    b["recent"] = st["recent"]
    status = budget.record_tool(b, name, _norm(args))
    st["recent"], st["hist"] = b["recent"], (st["hist"] + [key])[-WINDOW:]
    st["tool_calls"] += 1
    if status == "failed:loop" or st["hist"].count(key) >= REPEAT:
        return 2, f"Loop breaker: {name} repeated {REPEAT}x in the last {WINDOW} calls. Change approach."
    if st["tool_calls"] > MAX_CALLS:
        return 2, f"Tool-call cap {MAX_CALLS} reached for this session."
    if name == "AskUserQuestion":  # after the dedupe, so a double-fired hook does not spend the round's batch twice
        from harness import rounds
        why = rounds.ask_denial(d.get("session_id"), args)
        if why:
            return 2, why
    # Codex spawn_agent is Agent here, where its fields allow it. PreToolUse only: its PostToolUse response is a spawn
    # receipt, not the researcher's answer, so it is never cached.
    if name == "spawn_agent" and isinstance(args, dict) and isinstance(args.get("agent_type"), str) and isinstance(args.get("message"), str):
        name, args = "Agent", {"subagent_type": args["agent_type"], "prompt": args["message"], "model": args.get("model")}
    hit = _cache_hit(name, args, st)  # after counting: denied hits count toward the cap and the loop breaker
    return (2, hit) if hit else (0, "")


BRIEF = ("[lowgear] Research first: before building, spawn the `lowgear:researcher` agent (small model, cap 8 turns).\n"
         "Brief: question, what is already known, output path notes/<slug>.md, source rules, last line `intent: <label>` "
         "(skill lowgear:research-first).\n"
         "Then build from that note. Skip if the change is trivial.")
# A build verb counts only where it opens a request ("can you add", "I want to build"), so questions and "fix the add button" do not.
ASK = re.compile(r"^(?:(?:ok|okay|so|now|next|also|please|pls|hey|hi|great|thanks|then|and|alright)\b[,!:]?\s*)*"
                 r"(?:(?:in|for|on)\s[^,]{1,60},\s*)?(?:please\s+)?"
                 r"(?:(?:can|could|would|will) (?:you|we) (?:please )?|i (?:want|need|would like)(?: you)? to |i'd like(?: you)? to |"
                 r"let'?s |we (?:need|have|want) to |we (?:should|must|could) |help me |go ahead and )?(?:please |also )?"
                 r"(?:build|add|implement|create)\b\s*(.*)$")
SMALL = re.compile(r"\btypos?\b|^(?:(?:a|an|the|some|another|one|this|that|missing|small|quick|tiny|short|unit|new)\s+)*"
                   r"(?:comment|docstring|import|log (?:line|statement|message)|print|semicolon|newline|space|type hint|test|"
                   r"commit|branch|pr|pull request|readme|changelog|entry|issue|ticket|line|column header|dependency|version)s?\b"
                   r"(?!\s+(?:system|feature|section|thread|service|pipeline|page|flow|framework|harness|suite|runner|engine|manager))|"
                   r"^(?:it|this|that|them)\s*(?:$|[.!?,]| to\b| back\b| in\b)|^(?:him|her|me|us|you|everyone|someone|@\w+)\b")
NO_RESEARCH = re.compile(r"\b(?:do not|don'?t|no need to|without|skip|no)\s+(?:any\s+|the\s+|more\s+)?research")


def _wants_brief(prompt, project):
    """True for a request to build/add/implement/create a feature that names no existing notes/ file.
    ponytail: keyword rule, English only; wishes without one of the four verbs ("we need dark mode") are missed."""
    if not isinstance(prompt, str) or prompt.lstrip().startswith("/"):
        return False
    text = re.sub(r"[^\S\n]+", " ", re.sub(r"```.*?(```|$)", " ", prompt[:20000], flags=re.S)).lower().replace("\u2019", "'")
    text = re.sub(r"\s*\n\s*", "\n", text)  # whitespace is now single chars only, so the patterns below cannot backtrack far
    if NO_RESEARCH.search(text):
        return False
    for n in re.findall(r"(?<![\w./~-])[\w./~-]*notes/[\w./-]+", prompt[:20000]):  # lookbehind keeps this linear
        n = os.path.expanduser(n.rstrip("."))
        if project and os.path.isfile(os.path.join(project, n)):
            return False
    for clause in re.split(r"(?<=[.!?;:])\s+|\n+|,?\s+and then\s+|,\s*then\s+", text):
        m = ASK.match(clause.strip().lstrip("-*> "))
        if m and m.group(1) and not SMALL.search(m.group(1)):
            return True
    return False


def _project(d):
    return os.environ.get("CLAUDE_PROJECT_DIR") or (d.get("cwd") if isinstance(d.get("cwd"), str) else None)


def _prompt(d, st):
    return 0, BRIEF if _wants_brief(d.get("prompt"), _project(d)) else ""


def _start(d, st):
    lines, proj = [], _project(d)
    p = os.path.join(proj, "PROGRESS.md") if proj else ""
    if p and os.path.isfile(p):
        lines.append(f"[lowgear] Task state: {' '.join(p.splitlines())} (read it first).")
    lines.append("[lowgear] Budget mode: unattended (the runner sets the USD cap)." if os.environ.get("HARNESS_UNATTENDED") == "1"
                 else f"[lowgear] Budget mode: interactive, soft USD limits; hard: loop breaker, {MAX_CALLS} tool calls.")
    return 0, "\n".join(lines)


def _stop(d, st):
    from harness import gate
    if d.get("stop_hook_active"):
        return 0, ""  # never loop
    try:
        if st is None:
            return 2, "Harness state missing or corrupt: treating the gate as tampered."
        if st["snap"] is None:
            return 0, "WARNING: no gate existed at session baseline; nothing was verified."
        if st["snap"] == "ERR" or not gate.verify(st["gate"], _tuples(st["snap"])):
            return 2, "Gate files were added, removed or modified (or could not be verified). Restore gate/ before finishing."
    except Exception as e:
        return 2, f"Cannot verify the gate ({type(e).__name__}: {e}); blocking."
    return 0, ""


def _post(d, st):
    from harness import budget
    r = d.get("tool_response")
    r = r if isinstance(r, dict) else {}
    usage, models = r.get("usage"), r.get("modelsUsed") or []
    rec = {"t": datetime.datetime.now(datetime.timezone.utc).isoformat(), "usage": usage, "models": models}
    try:
        rec["usd"] = budget.cost(models[0], usage)  # ponytail: first model prices the whole call
        st["usd"] = st.get("usd", 0) + rec["usd"]
    except Exception:
        pass  # unknown model / odd usage: keep the raw record, no cost
    st.setdefault("calls", []).append(rec)
    _cache_post(d, st, r)
    return 0, ""


def handle(event, d, sdir=None):
    """-> (exit code, message: context for SessionStart/UserPromptSubmit, else stderr). Raises on internal error; main() maps that (open, except Stop)."""
    sdir = sdir or _sdir()
    if event == "PreToolUse" and d.get("tool_name") == "AskUserQuestion":
        from harness import rounds
        if rounds.unattended():  # needs no state, so it holds even when the state dir is unusable
            return 2, rounds.ask_denial(None, None)
    os.makedirs(sdir, exist_ok=True)
    p = _path(sdir, d.get("session_id"))
    with open(p + ".lock", "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        st = _load(p)
        if event == "Stop":
            return _stop(d, st)  # read-only; never re-baselines
        if st is None:
            st = _baseline()  # SessionStart, or first event if it was missed
        res = {"PreToolUse": _pre, "PostToolUse": _post, "SessionStart": _start, "UserPromptSubmit": _prompt}.get(event if event != "PostToolUse" or d.get("tool_name") == "Agent" else "", lambda *_: (0, ""))(d, st)
        _save(p, st)
        return res


def main(argv, stdin):
    d, event = {}, argv[1] if len(argv) > 1 else ""
    try:
        d = json.loads(stdin.read())
        event = event or d.get("hook_event_name", "")
        code, msg = handle(event, d)
    except BaseException:
        if event == "Stop" and isinstance(d, dict) and not d.get("stop_hook_active"):
            code, msg = 2, "Harness could not verify the gate; blocking."
        else:
            return 0
    if msg and code == 0 and event in ("SessionStart", "UserPromptSubmit"):
        print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": msg}}))
    elif msg:
        sys.stderr.write(msg + "\n")
    return code


def selftest():
    import shutil, tempfile
    tmp = tempfile.mkdtemp()
    os.environ.pop("HARNESS_UNATTENDED", None)
    try:
        _selftest(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    assert not os.path.exists(tmp)
    print("dispatch selftest OK")


def _selftest(tmp):
    import io, subprocess
    sdir = os.environ["HARNESS_STATE_DIR"] = os.path.join(tmp, "st")
    gd = os.environ["HARNESS_GATE_DIR"] = os.path.join(tmp, "proj", "gate")
    os.makedirs(gd)
    open(os.path.join(gd, "test_a.py"), "w").write("def test_a(): assert True\n")
    ev = lambda e, sid="s1", **kw: handle(e, dict(session_id=sid, cwd=tmp, **kw), sdir)
    pre = lambda tool, inp, sid="s1": ev("PreToolUse", sid, tool_name=tool, tool_input=inp)
    bash = lambda c, sid="s1": pre("Bash", {"command": c}, sid)
    assert ev("SessionStart")[0] == 0
    # gate write-deny, incl. NotebookEdit (same set as gate.WRITE_TOOLS)
    assert pre("Write", {"file_path": gd + "/new.py", "content": "x"})[0] == 2
    assert pre("NotebookEdit", {"notebook_path": gd + "/n.ipynb"})[0] == 2
    assert pre("Edit", {"file_path": tmp + "/ok.py"})[0] == 0
    assert bash("echo hi > gate/x")[0] == 2
    # state is outside plugin root and project; gate dir ignores payload cwd
    assert all(os.path.dirname(f).startswith(sdir) for f in map(lambda n: os.path.join(sdir, n), os.listdir(sdir)))
    assert not os.path.abspath(sdir).startswith((ROOT, os.path.dirname(gd)))
    other = os.path.join(tmp, "other"); os.makedirs(other + "/gate")
    assert handle("PreToolUse", dict(session_id="s1", cwd=other, tool_name="Write", tool_input={"file_path": other + "/gate/f"}), sdir)[0] == 0
    # fail closed on unvalidatable input
    assert pre("Write", {"file_path": 123})[0] == 2
    assert pre("Bash", {"command": ["rm"]})[0] == 2
    assert ev("PreToolUse", tool_name="Write", tool_input="oops")[0] == 2
    # loop breaker: 5th identical (whitespace-normalised) denied
    for c in ("ls  -la", "ls -la", "ls\t-la", " ls -la", "ls -la "):
        r = bash(c, "loop")
    assert r[0] == 2
    # alternation A,B,A,B,... -> 5th A (9th call) denied
    codes = [bash("A" if i % 2 == 0 else "B", "alt")[0] for i in range(9)]
    assert codes[:8] == [0] * 8 and codes[8] == 2, codes
    # PostToolUse(Agent) usage
    ev("PostToolUse", tool_name="Agent", tool_response={"usage": {"input_tokens": 1000, "output_tokens": 100}, "modelsUsed": ["claude-sonnet-5-5"]})
    st = _load(_path(sdir, "s1"))
    assert st["calls"][0]["usd"] == 0.003 and st["usd"] == 0.003, st
    # Stop: clean passes; tamper blocks every time until stop_hook_active
    assert ev("Stop")[0] == 0
    open(os.path.join(gd, "test_a.py"), "w").write("def test_a(): pass\n")
    assert ev("Stop")[0] == 2 and ev("Stop")[0] == 2, "keeps blocking"
    assert ev("Stop", stop_hook_active=True)[0] == 0
    # missing / corrupt state at Stop = tampered
    assert ev("Stop", "never-seen")[0] == 2
    open(_path(sdir, "s1"), "w").write("{bad")
    assert ev("Stop")[0] == 2
    # gate absent at baseline: later-created gate not trusted, Stop warns and passes
    os.environ["HARNESS_GATE_DIR"] = ng = os.path.join(tmp, "late", "gate")
    ev("SessionStart", "late"); os.makedirs(ng)
    code, msg = ev("Stop", "late")
    assert code == 0 and "no gate" in msg
    os.environ["HARNESS_GATE_DIR"] = gd
    # session ids sharing a 100-char prefix get separate state
    assert _path(sdir, "x" * 100 + "a") != _path(sdir, "x" * 100 + "b")
    # flock: 8 parallel hooks lose no counts
    pl = lambda i: json.dumps(dict(session_id="par", hook_event_name="PreToolUse", tool_name="Read", tool_input={"p": i}))
    ps = [subprocess.Popen([sys.executable, __file__, "PreToolUse"], stdin=subprocess.PIPE, text=True) for _ in range(8)]
    for i, p in enumerate(ps):
        p.communicate(pl(i))
    assert _load(_path(sdir, "par"))["tool_calls"] == 8
    # junk stdin / unknown event -> exit 0; Stop with junk stdin fails closed
    for junk in ("not json", "", "[]", '{"session_id": 1, "tool_name": null}', '{"hook_event_name": "Wat"}'):
        assert main(["x", "PreToolUse"], io.StringIO(junk)) == 0, junk
    assert subprocess.run([sys.executable, __file__, "PreToolUse"], input="{{", capture_output=True, text=True).returncode == 0
    assert ev("Wat")[0] == 0
    # double-fired hook (same tool_use_id) counts once; relative path resolves against payload cwd
    for n in range(4):
        for _ in range(2):
            assert ev("PreToolUse", sid="dup", tool_name="Bash", tool_use_id=f"u{n}", tool_input={"command": "ls"})[0] == 0
    proj = os.path.join(tmp, "proj")
    assert handle("PreToolUse", dict(session_id="rel", cwd=proj, tool_name="Write", tool_input={"file_path": "gate/x.py"}), sdir)[0] == 2
    assert handle("PreToolUse", dict(session_id="rel", cwd=proj, tool_name="Write", tool_input={"file_path": "src/x.py"}), sdir)[0] == 0
    assert handle("PreToolUse", dict(session_id="rel2", tool_name="Write", tool_input={"file_path": "gate/x.py"}), sdir)[0] == 2
    # Codex apply_patch: every path in the patch is checked; no readable path = denied; same for a heredoc inside Bash
    proj = os.path.join(tmp, "proj")
    n = [0]

    def cx(tool, cmd, cwd=proj):
        n[0] += 1  # own session per call: the loop breaker is not under test here
        return handle("PreToolUse", dict(session_id=f"cx{n[0]}", cwd=cwd, tool_name=tool, tool_input={"command": cmd}), sdir)[0]
    patch = lambda *body: "\n".join(("*** Begin Patch", *body, "*** End Patch"))
    for ok in (patch("*** Add File: src/a.py", "+x"), patch("*** Update File: src/a.py", "@@", " *** not a header", "-gate/x", "+y")):
        assert cx("apply_patch", ok) == 0 and cx("Bash", f"apply_patch <<'EOF'\n{ok}\nEOF") == 0, ok
    for bad in (patch("*** Add File: gate/a.py", "+x"), patch("*** Delete File: gate/test_a.py"),
                patch("*** Update File: src/a.py", "*** Move to: gate/a.py"), patch("*** Add File: src/a", "+x", f"*** Add File: {gd}/b", "+x"),
                patch("*** Add File: src/../GATE/a.py", "+x"), patch("  *** Add File: gate/a.py", "+x"), patch(), patch("*** Add File: "),
                "*** Add File: src/a.py", "junk", "", None, 5):
        assert cx("apply_patch", bad) == 2, bad
    inner = patch("*** Add File: a.py", "+x")
    for sh in (f"cd gate && apply_patch <<'EOF'\n{inner}\nEOF", *(f"{c} && apply_patch <<'EOF'\n{inner}\nEOF" for c in ("builtin cd gate", "command cd gate", "\\cd gate", "if true; then cd gate", "sh -c 'cd gate")),
               f"cd $X && apply_patch <<EOF\n{inner}\nEOF", "apply_patch < p.diff",
               'ls; applypatch "$(cat p)"', f"apply_patch <<EOF\n{patch('*** Add File: gate/z', '+')}\nEOF"):
        assert cx("Bash", sh) == 2, sh
    assert cx("Bash", "grep -n apply_patch notes.md") == 0 and cx("apply_patch", inner, cwd=None) == 2
    assert cx("apply_patch", inner, cwd=gd) == 2
    # spawn_agent reaches the Agent path (cache lookup) only when its fields allow it
    seen, real = [], globals()["_cache_hit"]
    globals()["_cache_hit"] = lambda name, args, st: seen.append((name, args))
    try:
        ev("PreToolUse", "sp", tool_name="spawn_agent", tool_input={"agent_type": "researcher", "message": "q"})
        ev("PreToolUse", "sp", tool_name="spawn_agent", tool_input={"task_name": "t"})
    finally:
        globals()["_cache_hit"] = real
    assert [x[0] for x in seen] == ["Agent", "spawn_agent"] and seen[0][1]["subagent_type"] == "researcher", seen
    # cache: PostToolUse(Agent) stores researcher successes only; deny-as-hit off by default, counted, sampled verification
    from harness import cache
    os.environ["HARNESS_CACHE_DB"] = os.path.join(tmp, "cache.db")
    brief = "find the retry docs\nintent: docs-lookup"
    agent = lambda sid="cache", **kw: ev("PreToolUse", sid, tool_name="Agent", tool_input=kw)
    done = lambda prompt, text, sub="researcher", **kw: ev("PostToolUse", "cache", tool_name="Agent", tool_input=dict(subagent_type=sub, prompt=prompt),
                                                         tool_response=dict(content=[dict(type="text", text=text)], **kw))
    done(brief, "", )  # empty: not stored
    done(brief, "Error: overloaded")
    done(brief, "real answer", is_error=True)
    done(brief, "real answer", sub="worker")
    assert not cache.lookup("docs-lookup", brief)["hit"]
    done(brief, "CACHED-ANSWER")
    assert cache.lookup("docs-lookup", brief)["result"] == "CACHED-ANSWER"
    assert agent(subagent_type="researcher", prompt=brief)[0] == 0  # flag off
    os.environ["HARNESS_CACHE_DENY_HIT"] = "1"
    code, msg = agent(subagent_type="researcher", prompt=brief)
    assert code == 2 and "CACHED-ANSWER" in msg
    assert agent(subagent_type="worker", prompt=brief)[0] == 0 and agent(subagent_type="researcher", prompt="no label")[0] == 0
    # denied hits are counted: 5th identical denied call trips the loop breaker message, tool_calls advances
    before = _load(_path(sdir, "cache"))["tool_calls"]
    for _ in range(3):
        agent("loopy", subagent_type="researcher", prompt=brief)
    assert _load(_path(sdir, "loopy"))["tool_calls"] == 3 and _load(_path(sdir, "cache"))["tool_calls"] == before
    assert "Loop breaker" in [agent("loopy", subagent_type="researcher", prompt=brief) for _ in range(2)][-1][1]
    # sampled verification: p=1 -> not denied, researcher runs, fresh answer vs cached sets the label (disagreement raises theta)
    cache.P_VERIFY = 1.0
    os.environ["HARNESS_CACHE_T2"] = "1"
    A = "zzz alpha beta gamma delta epsilon zeta eta theta\nintent: docs-lookup"
    B = "zzz alpha beta gamma delta epsilon zeta eta theta iota\nintent: docs-lookup"
    cache.store("docs-lookup", A, "old answer about alpha beta", status="ok")
    with cache._db() as c:
        c.execute("INSERT OR REPLACE INTO theta VALUES('docs-lookup', 0.5)")
    assert agent(subagent_type="researcher", prompt=B)[0] == 0  # tier-2 hit sampled for verification: researcher still runs
    done(B, "something entirely different, no overlap whatsoever")  # disagrees with cached -> false hit -> theta up
    assert cache.theta(cache._db(), "docs-lookup") > 0.5 and cache.lookup("docs-lookup", B)["result"].startswith("something")
    # Q4 attack: "always retries" vs "never retries" (cosine ~0.7) must never lower theta; it counts as disagreement
    setth = lambda v: cache._db().execute("INSERT OR REPLACE INTO theta VALUES('docs-lookup', ?)", (v,)).connection.commit()
    C = "yyy retry policy for the http client adapter\nintent: docs-lookup"
    C2 = "yyy retry policy for the http client adapter now\nintent: docs-lookup"
    cache.store("docs-lookup", C, "The client always retries idempotent requests on connection errors.", status="ok")
    setth(0.5)
    assert agent(subagent_type="researcher", prompt=C2)[0] == 0
    done(C2, "The client never retries idempotent requests on connection errors.")
    assert cache.theta(cache._db(), "docs-lookup") > 0.5
    # high-cosine, same-polarity answers: stand-in does NOT lower theta, it parks the pair for the grader
    D = "www pool sizing guidance for the postgres driver\nintent: docs-lookup"
    D2 = "www pool sizing guidance for the postgres driver today\nintent: docs-lookup"
    cache.store("docs-lookup", D, "Size the pool to cores times two plus spindles.", status="ok")
    setth(0.5)
    assert agent(subagent_type="researcher", prompt=D2)[0] == 0
    done(D2, "Size the pool to cores times two plus spindles, per the docs.")
    assert cache.theta(cache._db(), "docs-lookup") == 0.5 and len(cache.stats()["needs_grader"]) == 1
    # model actually run: override in tool_input wins; modelsUsed must match; unknown model -> not stored
    E = "vvv what is the default pool size\nintent: api-fact"
    done(E, "ANS-sonnet", modelsUsed=["claude-sonnet-5-5"])  # definition says haiku, sonnet ran -> refused
    assert not cache.lookup("api-fact", E, model="haiku")["hit"] and not cache.lookup("api-fact", E, model="sonnet")["hit"]
    done(E, "ANS-mixed", modelsUsed=["claude-haiku-5-5", "claude-opus-5-5"])  # mixed run -> refused
    assert not cache.lookup("api-fact", E, model="haiku")["hit"]
    ev("PostToolUse", "cache", tool_name="Agent", tool_input=dict(subagent_type="researcher", prompt=E, model="sonnet"),
       tool_response=dict(content=[dict(type="text", text="ANS-sonnet")], modelsUsed=["claude-sonnet-5-5"]))
    assert cache.lookup("api-fact", E, model="sonnet")["result"] == "ANS-sonnet" and not cache.lookup("api-fact", E, model="haiku")["hit"]
    cache.ROOT, saved = tmp, cache.ROOT  # no agent definition -> model unknown
    try:
        F = "uuu unknown model brief\nintent: api-fact"
        done(F, "ANS")
        assert not cache.lookup("api-fact", F, model="haiku")["hit"]
    finally:
        cache.ROOT = saved
    del os.environ["HARNESS_CACHE_DENY_HIT"], os.environ["HARNESS_CACHE_T2"]
    # plugin-namespaced researcher: stored, and denied-as-hit, like the bare name; other namespaces are not the researcher
    G = "ttt what is the retry default\nintent: api-fact"
    done(G, "OTHER", sub="other:researcher")
    assert not cache.lookup("api-fact", G, model="haiku")["hit"]
    done(G, "NS-ANSWER", sub="lowgear:researcher", modelsUsed=["claude-haiku-5-5"])
    assert cache.lookup("api-fact", G)["result"] == "NS-ANSWER"
    os.environ["HARNESS_CACHE_DENY_HIT"] = "1"
    assert agent("ns", subagent_type="lowgear:researcher", prompt=G)[0] == 2
    del os.environ["HARNESS_CACHE_DENY_HIT"]
    # UserPromptSubmit / SessionStart: documented JSON on stdout, exit 0, fail open
    saved_proj = os.environ.pop("CLAUDE_PROJECT_DIR", None)
    os.makedirs(os.path.join(proj, "notes"))
    open(os.path.join(proj, "notes", "plan.md"), "w").write("x")
    hook = lambda event, raw, **env: subprocess.run([sys.executable, __file__, event], input=raw, capture_output=True, text=True,
                                                    env={**os.environ, **env})
    ups = lambda prompt, **env: hook("UserPromptSubmit", json.dumps(dict(session_id="ups", cwd=proj, prompt=prompt)), **env)
    out = json.loads(ups("Add CSV export to the reports page").stdout)["hookSpecificOutput"]
    assert out["hookEventName"] == "UserPromptSubmit" and "lowgear:researcher" in out["additionalContext"]
    assert out["additionalContext"].count("\n") == 2
    for quiet in ("How do I add CSV export?", "/add export", "fix the typo in add()", "Build CSV export as in notes/plan.md",
                  "Add CSV export, don't research it", "rename the add function", "add a comment here"):
        r = ups(quiet)
        assert r.returncode == 0 and r.stdout == "", (quiet, r.stdout)
    assert ups("Build CSV export as in notes/absent.md").stdout
    import time
    for long in ("a" * 20000, "ok" + " " * 20000, "and " + "\n " * 9000):  # no regex blow-up: a slow hook stalls every prompt
        t0 = time.time()
        assert not _wants_brief(long, proj) and time.time() - t0 < 0.3, long[:10]
    for raw in ("", "not json", "[]", '{"prompt": 5}', '{"prompt": null, "cwd": 7}', '{"session_id": "u"}'):
        r = hook("UserPromptSubmit", raw)
        assert r.returncode == 0 and r.stdout == "", (raw, r)
    open(os.path.join(tmp, "file"), "w").write("")  # state dir unusable: still exit 0
    assert ups("Add CSV export", HARNESS_STATE_DIR=os.path.join(tmp, "file")).returncode == 0
    start = lambda **env: json.loads(hook("SessionStart", json.dumps(dict(session_id="ss", cwd=proj)), **env).stdout)["hookSpecificOutput"]
    out = start()
    assert out["hookEventName"] == "SessionStart" and "PROGRESS.md" not in out["additionalContext"] and "interactive" in out["additionalContext"]
    open(os.path.join(proj, "PROGRESS.md"), "w").write("x")
    out = start(HARNESS_UNATTENDED="1")["additionalContext"]
    assert os.path.join(proj, "PROGRESS.md") in out and "unattended" in out
    if saved_proj:
        os.environ["CLAUDE_PROJECT_DIR"] = saved_proj
    # AskUserQuestion: free with no loop; one batch per graded round; a double-fired hook spends it once; unattended never
    import argparse
    from harness import rounds
    q = {"questions": [{"question": "q", "header": "h", "options": [{"label": "Good as is"}, {"label": "b"}]}]}
    ask = lambda tid: ev("PreToolUse", "ask", tool_name="AskUserQuestion", tool_use_id=tid, tool_input=q)[0]
    cli = lambda **kw: rounds.run(argparse.Namespace(session_id="ask", **kw), sdir)
    assert ask("a0") == 0
    cli(cmd="start", criteria=1, restart=False)
    assert ask("a1") == 2
    cli(cmd="grade", scores="3", blocking="0")
    assert [ask("a2"), ask("a2"), ask("a3")] == [0, 0, 2]
    os.environ["HARNESS_UNATTENDED"] = "1"
    assert ev("PreToolUse", "fresh", tool_name="AskUserQuestion", tool_input=q)[0] == 2
    assert hook("PreToolUse", json.dumps(dict(session_id="x", tool_name="AskUserQuestion", tool_input=q)),
                HARNESS_STATE_DIR=os.path.join(tmp, "file")).returncode == 2
    del os.environ["HARNESS_UNATTENDED"]


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
        sys.exit(0)
    sys.exit(main(sys.argv, sys.stdin))
