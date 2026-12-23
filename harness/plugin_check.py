"""Static plugin check. Zero API calls."""
import json, os, pathlib, re, shutil, subprocess, sys, tempfile

R = pathlib.Path(__file__).resolve().parent.parent


def fm(p):
    m = re.match(r"---\n(.*?)\n---", p.read_text(), re.S)
    assert m, f"no frontmatter: {p}"
    d = dict(l.split(": ", 1) for l in m.group(1).split("\n") if ": " in l)
    for k, v in d.items():  # no YAML parser in stdlib: reject the plain-scalar traps, require quoted values to be one JSON string
        if v.startswith('"'):
            assert isinstance(json.loads(v), str), f"bad quoted {k}: {p}"
        else:
            assert ": " not in v and " #" not in v and not v.endswith(":") and v[:1] not in "'[{&*!|>%@`", f"quote {k}: {p}"
    return d


def tree(root):
    return {str(p.relative_to(root)): p.read_bytes() if p.is_file() else None for p in root.rglob("*")}


def read_only_tree():
    """Codex pins a hash of the plugin and disables its hooks on any change: running every hook event (both hosts) and
    every skill command must leave a clean copy byte-identical."""
    with tempfile.TemporaryDirectory() as d:
        d = pathlib.Path(d).resolve()
        copy, inbox = d / "plugin", d / "inbox"
        shutil.copytree(R, copy, ignore=shutil.ignore_patterns("__pycache__", ".git", ".venv", "state"))
        inbox.mkdir(mode=0o700); (d / "home").mkdir(); (d / "gate").mkdir()
        for name in ("q-s-retry1.txt", "r-s-retry1.txt", "ui-s-header1.txt"):
            (inbox / name).write_text("add a button")
        env = {k: v for k, v in os.environ.items() if k != "PYTHONDONTWRITEBYTECODE" and not k.startswith(("HARNESS_", "CLAUDE_"))}
        env.update(PATH=f"{pathlib.Path(sys.executable).parent}{os.pathsep}{env['PATH']}", HOME=str(d / "home"),
                   CLAUDE_PLUGIN_ROOT=str(copy), CLAUDE_SESSION_ID="s", HARNESS_STATE_DIR=str(d / "st"),
                   HARNESS_GATE_DIR=str(d / "gate"), HARNESS_CACHE_INBOX=str(inbox))
        sh = lambda cmd, stdin="": subprocess.run(cmd, shell=True, cwd=d, env=env, input=stdin, capture_output=True, text=True, timeout=30)
        before = tree(copy)
        for f in ("hooks/hooks.json", "codex/hooks.json"):
            for ev, groups in json.loads((copy / f).read_text())["hooks"].items():
                for g in groups:
                    for h in g["hooks"]:
                        assert h["command"].startswith("python3 -B "), h["command"]
                        for tool in ("Agent", "Bash", "apply_patch"):
                            r = sh(h["command"], json.dumps(dict(
                                session_id="s", cwd=str(d), hook_event_name=ev, tool_name=tool, prompt="add a settings page",
                                tool_input=dict(command="ls", subagent_type="researcher", prompt="q\nintent: api-fact"))))
                            assert r.returncode in (0, 2) and "Traceback" not in r.stderr, (ev, r.returncode, r.stderr)
        cmds = [l for s in sorted(copy.glob("skills/*/SKILL.md")) for l in re.findall(r"python3 [^\n`]*\.py[^\n`]*", s.read_text())]
        assert len(cmds) >= 8, cmds
        shared = [x for q in copy.glob("skills/*/SKILL.md") for x in re.findall(r"/tmp/harness-cache/[^\s`]+", q.read_text())
                  if "${CLAUDE_SESSION_ID}" not in x]
        assert not shared, f"inbox names two sessions could share: {shared}"
        for c in cmds:
            assert c.startswith("python3 -B "), c
            r = sh(c.replace("/tmp/harness-cache", str(inbox)).replace("KEY --", "0" * 64 + " --"))
            assert "refus" not in r.stderr and "No such file" not in r.stderr, (c, r.stderr)  # the names in the skills are accepted
            assert r.returncode in (0, 1, 2) and "Traceback" not in r.stderr, (c, r.returncode, r.stderr)
        after = tree(copy)
        assert after == before, f"plugin tree changed: {sorted(k for k in before.keys() | after.keys() if before.get(k, 0) != after.get(k, 0))}"


def main():
    if shutil.which("claude"):
        r = subprocess.run(["claude", "plugin", "validate", "."], cwd=R, capture_output=True, text=True)
        print(r.stdout + r.stderr)
        assert r.returncode == 0, "claude plugin validate failed"
    else:
        print("note: claude CLI not found, skipping plugin validate")
    hooks = json.loads((R / "hooks/hooks.json").read_text())["hooks"]
    for ev, groups in hooks.items():
        for g in groups:
            for h in g["hooks"]:
                m = re.search(r'\$\{CLAUDE_PLUGIN_ROOT\}/(\S+?)"?(\s|$)', h["command"])
                assert m and (R / m.group(1)).exists(), f"{ev}: missing script in {h['command']}"
    # s3 §1.2 hook map: (event, matcher, onFailure)
    want = sorted([
        ("SessionStart", None, None), ("UserPromptSubmit", None, None),
        ("PreToolUse", "Write|Edit|MultiEdit|NotebookEdit|Bash", "block"), ("PreToolUse", "*", "block"),
        ("PreToolUse", "Agent", None), ("PostToolUse", "Agent", None),
        ("Stop", None, "block"), ("PreModelSwitch", None, None)], key=str)
    got = sorted([(ev, g.get("matcher"), g["hooks"][0].get("onFailure")) for ev, gs in hooks.items() for g in gs], key=str)
    assert got == want, f"hook map mismatch: {got}"
    # dispatch must exit 0 whatever happens
    ro = tempfile.mkdtemp(); os.chmod(ro, 0o500)
    for root in (ro, "/nonexistent/x"):
        for inp in ("", "not json", "{}"):
            r = subprocess.run([sys.executable, str(R / "hooks/dispatch.py"), "PreToolUse"], input=inp,
                               env={**os.environ, "CLAUDE_PLUGIN_ROOT": root}, capture_output=True, text=True)
            assert r.returncode == 0, f"dispatch exit {r.returncode} root={root} stdin={inp!r}"
    os.chmod(ro, 0o700); os.rmdir(ro)
    for n, model in dict(researcher="haiku", grader="haiku", worker="sonnet", thinker="opus").items():
        a = fm(R / f"agents/{n}.md")
        assert a.get("model") == model, f"{n} model {a.get('model')}"
    assert fm(R / "agents/researcher.md").get("maxTurns") == "8", "researcher maxTurns"
    for s in (R / "skills").glob("*/SKILL.md"):
        a = fm(s)
        assert a.get("name") and a.get("description"), f"skill {s}"
    for p in R.rglob("*"):
        if p.is_file() and not set(p.relative_to(R).parts) & {".git", ".venv", "state", "notes", "__pycache__", "evals", "publish"} and p != pathlib.Path(__file__):
            assert "--bare" not in p.read_text(errors="ignore"), f"--bare in {p}"
    read_only_tree()
    print("plugin check OK")


if __name__ == "__main__":
    main()
