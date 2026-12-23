"""Test gate: write policy for gate/, sha256 snapshot/verify, gate run (LLM grader can only turn pass into fail)."""
import argparse, contextlib, hashlib, os, re, shlex, signal, subprocess, sys, tempfile, unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path

WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
BASH_WRITE = re.compile(r">|\b(rm|mv|cp|tee|chmod|chown|truncate|dd|install|ln)\b|\bsed\s+(-\S+\s+)*-\S*i")
TAIL = 2000

# Residual risks, out of scope for v1 (each needs an OS sandbox: gate/ read-only, no network, fresh venv):
# - Agent code imported by the tests runs inside the pytest process: it can patch pytest, forge the junit XML,
#   or rewrite gate files and restore them before the post-run verify (TOCTOU).
# - setsid() grandchildren leave our process group, so the final killpg misses them.
# - The venv on PATH (and its site-packages) is agent-writable; a patched pytest or .pth file runs with the gate.
# - A same-uid process outside our process group (e.g. a daemon left by the agent's Bash) can watch $TMPDIR and
#   plant a forged pyc under the PYTHONPYCACHEPREFIX dir, or r.xml when the tests os._exit(0). Needs a separate uid.
# - A frozen gate test that spawns `python -I`/`-E` drops PYTHONPYCACHEPREFIX and reads unhashed gate/__pycache__/*.pyc.
# Accepted known gap (user decision 2026-12-20, fixable without a sandbox, ~10 lines): agent code calling
#   pytest.skip()/xfail()/exit(returncode=0) inside a test yields `passed` with only the easy tests run.
#   Fix when needed: fail on skipped > 0 unless the manifest allows it, and require the junit test count to equal
#   the manifest's expected count. Also: _junit_ok raises ValueError on a non-integer attribute (catch it).
# Backstop: in the eval, hidden scoring tests run in a fresh container the agent never touched (s1-report 5.3).


def _norm(s):
    return unicodedata.normalize("NFC", str(s)).casefold()


def _inside(p, gate_dir):
    """True if p (resolved: symlinks, ..) is gate_dir or below it. samefile on each existing ancestor, so
    case-insensitive and normalisation-insensitive filesystems (APFS: GATE/, NFD names) cannot alias past it."""
    p = Path(os.path.realpath(p))
    return any(a.exists() and os.path.samefile(a, gate_dir) for a in (p, *p.parents))


def allowed(tool_name, tool_input, gate_dir):
    """(ok, reason). Pure policy for the SDK PreToolUse hook / can_use_tool (wired in B5)."""
    if tool_name in WRITE_TOOLS:
        p = tool_input.get("file_path") or tool_input.get("notebook_path") or tool_input.get("path") or ""
        if p and _inside(p, gate_dir):
            return False, f"{tool_name} into gate dir denied: {p}"
    elif tool_name == "Bash":
        cmd, g = _norm(tool_input.get("command", "")), os.path.realpath(gate_dir)
        names_gate = _norm(g) in cmd or _norm(gate_dir) in cmd or \
            re.search(rf"(^|[\s/'\"=]){re.escape(_norm(Path(g).name))}/", cmd)
        if names_gate and BASH_WRITE.search(cmd):
            return False, "Bash command writes to gate dir denied"
    # ponytail: Bash detection is best-effort (variables, cd gate && ..., python -c, symlinks slip through);
    # the sha256 check in verify() is the real guarantee. Upgrade path: run the agent in a sandbox with gate/ read-only.
    return True, ""


def snapshot(gate_dir):
    """{relative posix path: sha256 hex | ("link", target)}. Symlinks are recorded, never followed; one pointing outside
    gate_dir raises. Skipped: .pytest_cache and __pycache__/*.pyc only; run_gate never reads them (PYTHONPYCACHEPREFIX,
    no cacheprovider), so they need no hashing and are never deleted. Anything else in __pycache__ is user data."""
    root, real, out = Path(gate_dir), os.path.realpath(gate_dir), {}
    for r, ds, fs in os.walk(root):
        ds[:] = [d for d in ds if d != ".pytest_cache"]
        for n in ds + fs:
            p = Path(r, n)
            rel = p.relative_to(root).as_posix()
            if p.parent.name == "__pycache__" and n.endswith(".pyc"):
                continue
            if p.is_symlink():
                if not Path(os.path.realpath(p)).is_relative_to(real):
                    raise ValueError(f"symlink escapes gate dir: {rel}")
                out[rel] = ("link", os.readlink(p))
            elif p.is_file():
                out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def verify(gate_dir, snap):
    try:
        return snapshot(gate_dir) == snap  # added, removed, changed, retargeted all differ
    except ValueError:
        return False


def _junit_ok(path):
    """(ok, why). pytest writes the XML only at session end, so os._exit(0) mid-run leaves none."""
    try:
        suites = list(ET.parse(path).getroot().iter("testsuite"))
    except (OSError, ET.ParseError) as e:
        return False, f"junit xml missing or unparsable: {e}"
    n = lambda k: sum(int(s.get(k, 0)) for s in suites)
    if n("tests") - n("skipped") <= 0 or n("failures") + n("errors"):
        return False, f"junit: tests={n('tests')} skipped={n('skipped')} failures={n('failures')} errors={n('errors')}"
    return True, ""


def run_gate(gate_dir, snap, cmd, timeout, llm_grader=None, kind="pytest", wrap=None):
    """-> (status, notes). status: passed | failed:checksum | failed:gate | failed:timeout.
    notes: output tail for the router's retry, or the grader's notes. llm_grader(output) -> (ok, notes), may only veto.
    cmd MUST come only from the harness-owned task manifest, never from a file in the agent-writable repo (B5 wiring).
    kind="pytest" additionally requires a junit XML with tests run and no failures/errors; any other kind skips that.
    wrap(argv, temp dir) -> argv may put the command in a sandbox."""
    if not verify(gate_dir, snap):
        return "failed:checksum", "gate files were added, removed or modified"
    q = lambda s: shlex.quote(str(s))
    with tempfile.TemporaryDirectory() as t, tempfile.TemporaryFile() as f:
        xml = Path(t, "r.xml")
        opts = f"-p no:cacheprovider -c /dev/null --rootdir={q(gate_dir)} --confcutdir={q(gate_dir)}"
        env = dict(PATH=f"{Path(sys.executable).parent}:/usr/bin:/bin", HOME=t, TMPDIR=t, PYTHONDONTWRITEBYTECODE="1",
                   PYTHONPYCACHEPREFIX=str(Path(t, "pyc")),  # planted gate/**/__pycache__/*.pyc are never read
                   PYTEST_ADDOPTS=opts + (f" --junitxml={q(xml)}" if kind == "pytest" else ""))
        if wrap:
            cmd = wrap(["/bin/sh", "-c", cmd] if isinstance(cmd, str) else cmd, t)
        p = subprocess.Popen(cmd, shell=isinstance(cmd, str), cwd=gate_dir, env=env, stdout=f,
                             stderr=subprocess.STDOUT, start_new_session=True)
        timed_out = False
        try:
            p.wait(timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:  # always: background jobs left in the group could rewrite gate/ after we verify
            with contextlib.suppress(ProcessLookupError, PermissionError):  # macOS: EPERM if only zombies remain
                os.killpg(p.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                p.wait(5)
        f.seek(0)  # temp file, not a pipe: a setsid grandchild holding it cannot hang us
        out = f.read().decode(errors="replace")
        junit = _junit_ok(xml) if kind == "pytest" else (True, "")
    tail = out[-TAIL:]
    if timed_out:
        return "failed:timeout", tail
    if not verify(gate_dir, snap):
        return "failed:checksum", "tests modified the gate dir"
    if p.returncode != 0:
        return "failed:gate", tail
    if not junit[0]:
        return "failed:gate", f"{junit[1]}\n{tail}"
    if llm_grader:
        try:
            ok, notes = llm_grader(out)
        except Exception as e:
            return "failed:gate", f"grader error: {e!r}"
        if not ok:
            return "failed:gate", notes
    return "passed", tail


def selftest():
    with tempfile.TemporaryDirectory() as d:
        d = Path(d).resolve()
        g = d / "gate"
        g.mkdir()
        (g / "t.py").write_text("print('ok')\n")
        (d / "src").mkdir()
        (d / "link").symlink_to(g)
        W = lambda p, gd=g: allowed("Write", {"file_path": str(p)}, gd)[0]
        assert not W(g / "t.py") and not W(g / "new.py")
        assert not W(d / "src" / ".." / "gate" / "t.py"), "../ must not bypass"
        assert not W(d / "link" / "t.py"), "symlink must not bypass"
        assert not allowed("Edit", {"file_path": str(g / "t.py")}, g)[0]
        assert W(d / "src" / "a.py")
        assert not allowed("Bash", {"command": "echo x > gate/t.py"}, g)[0]
        assert not allowed("Bash", {"command": f"rm {g}/t.py"}, g)[0]
        assert not allowed("Bash", {"command": "echo x > GATE/t.py"}, g)[0]
        assert allowed("Bash", {"command": "cat gate/t.py"}, g)[0]
        assert allowed("Bash", {"command": "echo x > src/a.py"}, g)[0]
        # case and Unicode aliases (APFS is case- and normalisation-insensitive); vacuous only where the FS is not
        g2 = d / unicodedata.normalize("NFC", "gäte")
        g2.mkdir()
        for v, gd in ((d / "GATE", g), (d / unicodedata.normalize("NFD", "gäte"), g2), (d / "GÄTE", g2)):
            assert sys.platform != "darwin" or v.exists(), v
            assert not v.exists() or (not W(v / "new.py", gd) and not W(v / "x" / ".." / "t.py", gd)), v

        snap = snapshot(g)
        py = shlex.quote(sys.executable)  # path may contain spaces
        ok = f"{py} t.py"
        R = lambda gd, sn, c, to=10, gr=None: run_gate(gd, sn, c, to, gr, kind="cmd")
        assert R(g, snap, ok)[0] == "passed"  # no grader
        (g / "t.py").write_text("print('rigged')\n")
        assert R(g, snap, ok)[0] == "failed:checksum"  # tampered
        (g / "t.py").write_text("print('ok')\n")
        assert verify(g, snap)
        (g / "extra.py").write_text("")
        assert R(g, snap, ok)[0] == "failed:checksum"  # added
        (g / "extra.py").unlink()

        s, notes = R(g, snap, f"{py} -c 'print(\"boom\"); raise SystemExit(1)'", 10, lambda o: (True, ""))
        assert s == "failed:gate" and "boom" in notes  # grader cannot flip a fail
        s, notes = R(g, snap, ok, 10, lambda o: (False, "weak assertions"))
        assert s == "failed:gate" and notes == "weak assertions"  # grader can veto a pass
        assert R(g, snap, ok, 10, lambda o: (True, ""))[0] == "passed"
        assert R(g, snap, "sleep 5", 0.5)[0] == "failed:timeout"

        # real cache artifacts are ignored by the hash and left in place; nothing is deleted
        (g / "__pycache__").mkdir(); (g / "__pycache__" / "x.pyc").write_text("x")
        (g / ".pytest_cache").mkdir(); (g / ".pytest_cache" / "conftest.py").write_text("raise SystemExit(0)")
        assert R(g, snap, ok)[0] == "passed" and (g / "__pycache__" / "x.pyc").exists() and (g / ".pytest_cache").exists()
        # symlinks: dir link to outside, retargeted file link
        (g / "out").symlink_to(d / "src")
        assert R(g, snap, ok)[0] == "failed:checksum"
        (g / "out").unlink()
        (g / "ln").symlink_to("t.py"); snap2 = snapshot(g)
        (g / "ln").unlink(); (g / "ln").symlink_to("."); assert not verify(g, snap2)
        (g / "ln").unlink(); (g / "ln").symlink_to("t.py"); assert verify(g, snap2)
        (g / "ln").unlink()
        # removed file
        (g / "t.py").unlink()
        assert R(g, snap, ok)[0] == "failed:checksum"
        (g / "t.py").write_text("print('ok')\n")
        # test mutating the gate at runtime
        mut = f"{py} -c 'open(\"t.py\",\"w\").write(\"print(1)\")'"
        assert R(g, snap, mut)[0] == "failed:checksum"
        (g / "t.py").write_text("print('ok')\n")
        # parent PYTHONPATH not inherited
        os.environ["PYTHONPATH"] = "/leak"
        s, notes = R(g, snap, f"{py} -c 'import os; print(\"PP=\" + os.environ.get(\"PYTHONPATH\", \"\"))'")
        del os.environ["PYTHONPATH"]
        assert s == "passed" and "PP=\n" in notes, notes
        # grader exception
        def boom(o): raise RuntimeError("x")
        s, notes = R(g, snap, ok, 10, boom)
        assert s == "failed:gate" and "grader error" in notes
        # no process of the group survives a normal exit
        s, notes = R(g, snap, "sleep 30 & echo PID=$!")
        assert s == "passed", notes
        pid = int(re.search(r"PID=(\d+)", notes)[1])
        for _ in range(100):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            __import__("time").sleep(0.02)
        else:
            raise AssertionError(f"background child {pid} survived")

        try:
            import pytest
            from _pytest.assertion.rewrite import PYC_TAIL
        except ImportError:
            print("SKIP pytest checks: pytest not installed (uv sync --dev)")
        else:
            pt = d / "pt"
            pt.mkdir()
            src = "def test_a():\n    assert 1 == 2\n"
            (pt / "test_a.py").write_text(src)
            (pt / "data" / "__pycache__").mkdir(parents=True)
            (pt / "data" / "__pycache__" / "fixture.bin").write_bytes(b"\x00keep")
            snp = snapshot(pt)
            P = lambda gd, sn: run_gate(gd, sn, f"{py} -m pytest -q", 60)
            assert "data/__pycache__/fixture.bin" in snp  # user data in a __pycache__ dir is hashed
            assert P(pt, snp)[0] == "failed:gate"
            # parent-dir conftest forcing every report to passed must not load (--confcutdir)
            (d / "conftest.py").write_text(
                "import pytest\n@pytest.hookimpl(wrapper=True)\ndef pytest_runtest_makereport(item, call):\n"
                "    r = yield\n    r.outcome = 'passed'\n    return r\n")
            env = dict(PATH="/usr/bin:/bin", PYTHONDONTWRITEBYTECODE="1")
            ctl = lambda *a: subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *a],
                                            cwd=pt, env=env, capture_output=True).returncode
            assert ctl("-c", "/dev/null") == 0, "control: parent conftest should fool pytest without --confcutdir"
            assert P(pt, snp)[0] == "failed:gate"
            # forged pytest pyc of a passing test, valid for the failing source: works without the prefix, ignored with it
            code = compile(src.replace("1 == 2", "1 == 1"), str(pt / "test_a.py"), "exec")
            import importlib.util, marshal
            pyc = importlib.util.MAGIC_NUMBER + b"\x03\0\0\0" + importlib.util.source_hash(src.encode()) + marshal.dumps(code)
            (pt / "__pycache__").mkdir()
            (pt / "__pycache__" / ("test_a" + PYC_TAIL)).write_bytes(pyc)
            (d / "conftest.py").unlink()
            assert ctl() == 0, "control: forged pyc should fool a plain pytest run"
            assert verify(pt, snp) and P(pt, snp)[0] == "failed:gate"
            assert (pt / "data" / "__pycache__" / "fixture.bin").read_bytes() == b"\x00keep"  # preserved
            (pt / "data" / "__pycache__" / "fixture.bin").write_bytes(b"evil")
            assert P(pt, snp)[0] == "failed:checksum"
            (pt / "data" / "__pycache__" / "fixture.bin").write_bytes(b"\x00keep")
            # a passing suite passes; os._exit(0) at import exits 0 but leaves no junit XML
            (pt / "test_a.py").write_text(src.replace("1 == 2", "1 == 1"))
            assert P(pt, snapshot(pt))[0] == "passed"
            (pt / "test_a.py").write_text("import os\nos._exit(0)\n")
            s, notes = P(pt, snapshot(pt))
            assert s == "failed:gate" and "junit" in notes, (s, notes)
    print("gate selftest OK")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--selftest", action="store_true")
    if ap.parse_args().selftest:
        selftest()
    else:
        ap.print_help()
