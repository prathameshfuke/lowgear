"""UI skill detection and routing (R6, spec s3-plugin-spec.md 4). Stdlib only, zero API calls.
usage: python3 harness/skills.py detect | route --request-file P [--existing yes|no|unknown] [--new-component] [--session-id ID]
       | --selftest
The request is untrusted: it travels only in a file written by the model's Write tool (same inbox rules as harness/cache.py)."""
import argparse, glob, hashlib, json, os, re, sys

if not __package__:  # plain script: swap harness/ (its queue.py would shadow the stdlib) for the repo root
    sys.path[0] = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
from harness.cache import MAX_QUERY, _read  # noqa: E402

HALLMARK = ".agents/skills/hallmark/SKILL.md"
IMPECCABLE = ".claude/plugins/cache/impeccable/impeccable/*/skills/impeccable/SKILL.md"
SETTINGS = ".claude/settings.json"
WHERE = {"hallmark": "~/" + HALLMARK, "impeccable": f"~/{IMPECCABLE} + enabledPlugins in ~/{SETTINGS}"}


def detect(home=None):
    """-> {"hallmark": installed|missing, "impeccable": installed|missing|disabled}. Any check error = missing.
    ponytail: user settings only; a project-level enable/disable of impeccable is not read."""
    home = home or os.environ.get("HOME") or os.path.expanduser("~")
    out = {"hallmark": "missing", "impeccable": "missing"}
    try:
        if os.path.isfile(os.path.join(home, HALLMARK)):
            out["hallmark"] = "installed"
    except Exception:
        pass
    try:
        if glob.glob(os.path.join(glob.escape(home), IMPECCABLE)):
            with open(os.path.join(home, SETTINGS), encoding="utf-8") as f:
                on = json.load(f).get("enabledPlugins", {}).get("impeccable@impeccable")
            out["impeccable"] = "installed" if on is True else "disabled"
    except Exception:
        pass
    return out


def _named(request):
    """First skill the request names and does not negate. ponytail: word match; "a hallmark of" is skipped, odder idioms are not."""
    for m in re.finditer(r"\b(hallmark|impeccable)\b(?!\s+of\b)", request.lower()):
        if not re.search(r"\b(not|no|without|don'?t use|do not use|instead of)\s+(the\s+)?/?$", request.lower()[:m.start()]):
            return m.group(1)
    return None


def route(request, existing_design, new_component_in_app=False, detected=None):
    """-> {"skill": hallmark|impeccable|checklist, "reason", "notice": str|None}. One skill; never swaps to the other one."""
    detected = detect() if detected is None else detected
    name = _named(request)
    if name:
        skill, reason = name, "named in the request"
    elif existing_design:
        skill, reason = "impeccable", "existing design"
    elif new_component_in_app:
        skill, reason = "impeccable", "new component in an existing app"
    elif re.search(r"\b(critique|audit|polish|redesign)\b", request.lower()):
        skill, reason = "impeccable", "critique, audit, polish or redesign"
    elif existing_design is False:
        skill, reason = "hallmark", "new page or design"
    else:
        skill, reason = "impeccable", "ambiguous"
    state = detected.get(skill, "missing")
    if state == "installed":
        return {"skill": skill, "reason": reason, "notice": None}
    return {"skill": "checklist", "reason": f"{reason}; {skill} is {state}",
            "notice": f"Skill {skill} is {state} (checked {WHERE[skill]}); using the built-in UI checklist."}


def once(session_id, notice):
    """-> notice the first time in a session, else None. Own file (<hash>.ui), so the gate baseline is never touched.
    No session id or unwritable state dir: show the notice rather than lose it."""
    if not notice or not session_id:
        return notice
    d = os.environ.get("HARNESS_STATE_DIR") or os.path.expanduser("~/.local/state/agent-harness")
    try:
        os.makedirs(d, exist_ok=True)
        open(os.path.join(d, hashlib.sha256(str(session_id).encode()).hexdigest() + ".ui"), "x").close()
    except FileExistsError:
        return None
    except OSError:
        pass
    return notice


def main(argv):
    if "--selftest" in argv:
        selftest()
        return 0
    ap = argparse.ArgumentParser(prog="skills.py")
    sp = ap.add_subparsers(dest="cmd", required=True)
    sp.add_parser("detect")
    p = sp.add_parser("route", allow_abbrev=False)
    p.add_argument("--request-file", required=True, help="written with the Write tool, directly inside the inbox (default /tmp/harness-cache)")
    p.add_argument("--existing", choices=("yes", "no", "unknown"), default="unknown")
    p.add_argument("--new-component", action="store_true")
    p.add_argument("--session-id", help="without it the notice is shown on every call")
    a = ap.parse_args(argv)
    if a.cmd == "detect":
        print(json.dumps(detect()))
        return 0
    r = route(_read(a.request_file, MAX_QUERY), {"yes": True, "no": False}.get(a.existing), a.new_component)
    r["notice"] = once(a.session_id, r["notice"])
    print(json.dumps(r))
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
    print("skills selftest OK")


def fake_home(home, hallmark=True, impeccable=True, enabled=True):
    """Test fixture (also used by evals/features.py). enabled=None leaves the key out of settings.json."""
    for present, rel in ((hallmark, HALLMARK), (impeccable, IMPECCABLE.replace("*", "4.4.0"))):
        if present:
            os.makedirs(os.path.dirname(os.path.join(home, rel)), exist_ok=True)
            open(os.path.join(home, rel), "w").write("x")
    os.makedirs(os.path.join(home, ".claude"), exist_ok=True)
    with open(os.path.join(home, SETTINGS), "w") as f:
        json.dump({"enabledPlugins": {} if enabled is None else {"impeccable@impeccable": enabled}}, f)
    return home


def _selftest(tmp):
    import subprocess
    both = fake_home(tmp + "/both")
    none = fake_home(tmp + "/none", False, False, None)
    off = fake_home(tmp + "/off", enabled=False)
    ok = {"hallmark": "installed", "impeccable": "installed"}
    assert detect(both) == ok and detect(none) == {"hallmark": "missing", "impeccable": "missing"}
    assert detect(off)["impeccable"] == "disabled" and detect(fake_home(tmp + "/unset", enabled=None))["impeccable"] == "disabled"
    assert detect(fake_home(tmp + "/str", enabled="true"))["impeccable"] == "disabled"
    for bad in ("{not json", "[]", '{"enabledPlugins": []}'):
        open(os.path.join(off, SETTINGS), "w").write(bad)
        assert detect(off)["impeccable"] == "missing", bad
    os.remove(os.path.join(off, SETTINGS))
    assert detect(off) == {"hallmark": "installed", "impeccable": "missing"}
    os.environ["HOME"] = none
    assert detect()["hallmark"] == "missing"
    r = lambda *a, **kw: route(*a, detected=ok, **kw)["skill"]
    assert r("build a pricing page", False) == "hallmark" and r("tweak the header", True) == "impeccable"
    assert r("add a date picker", False, True) == "impeccable" and r("make it nicer", None) == "impeccable"
    assert r("redesign this page", None) == "impeccable" and r("critique the landing page", False) == "impeccable"
    assert r("use hallmark to redesign /about", True) == "hallmark" and r("run impeccable on a new page", False) == "impeccable"
    assert r("don't use hallmark, use impeccable", False) == "impeccable"
    assert r("a new page showing a hallmark of quality", False) == "hallmark"
    # never swap to the other skill
    got = route("build a new page", False, detected={"hallmark": "missing", "impeccable": "installed"})
    assert got["skill"] == "checklist" and "hallmark is missing" in got["notice"] and "\n" not in got["notice"]
    assert route("polish it", True, detected={"hallmark": "installed", "impeccable": "disabled"})["skill"] == "checklist"
    # notice once per session, in its own file, path-safe
    st = os.environ["HARNESS_STATE_DIR"] = tmp + "/state"
    assert once("s1", "n") == "n" and once("s1", "n") is None and once("s2", "n") == "n" and once(None, "n") == "n"
    assert once("../../evil", "n") == "n" and all(re.fullmatch(r"[0-9a-f]{64}\.ui", f) for f in os.listdir(st))
    # CLI as a plain script; the request only travels in a file
    box = os.environ["HARNESS_CACHE_INBOX"] = tmp + "/inbox"
    os.makedirs(box, mode=0o700)
    open(box + "/r.txt", "w").write("new page $(touch PWNED) `touch PWNED`; touch PWNED")
    run = lambda *a: subprocess.run([sys.executable, os.path.abspath(__file__), *a], capture_output=True, text=True, cwd=tmp)
    args = ("route", "--request-file", box + "/r.txt", "--existing", "no", "--session-id", "cli")
    a, b = run(*args), run(*args)
    assert a.returncode == 0 and json.loads(a.stdout)["skill"] == "checklist" and json.loads(a.stdout)["notice"], a
    assert json.loads(b.stdout)["notice"] is None and not os.path.exists(tmp + "/PWNED")
    assert json.loads(run("detect").stdout) == {"hallmark": "missing", "impeccable": "missing"}
    assert run("route", "--request-file", "/etc/hosts").returncode == 2 and run("route", "--request", "x").returncode == 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
