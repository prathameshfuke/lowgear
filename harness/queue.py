"""SQLite task queue: at-least-once via leases, idempotent enqueue. Times are UTC epoch seconds."""
import argparse, contextlib, signal, sqlite3, subprocess, sys, tempfile, time
from pathlib import Path

DB = "state/queue.db"
LEASE = 600  # seconds; a task must finish (or be re-claimed) within this
SCHEMA = """CREATE TABLE IF NOT EXISTS tasks(
 id INTEGER PRIMARY KEY, dedupe_key TEXT UNIQUE NOT NULL, title TEXT NOT NULL, done TEXT DEFAULT '',
 status TEXT NOT NULL DEFAULT 'pending', attempt INTEGER NOT NULL DEFAULT 0, lease_until REAL NOT NULL DEFAULT 0,
 budget REAL, result TEXT, created REAL NOT NULL, updated REAL NOT NULL)"""
TERMINAL = ("passed", "needs-user")  # plus any "failed:<reason>"


def connect(path=DB):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(path, timeout=30, isolation_level=None)  # autocommit; we BEGIN explicitly
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute(SCHEMA)
    return c


@contextlib.contextmanager
def tx(c):  # not re-entrant: nested tx() raises; nothing nests today
    c.execute("BEGIN IMMEDIATE")  # write lock: concurrent claimers serialize
    try:
        yield
        c.execute("COMMIT")
    except BaseException:
        c.execute("ROLLBACK")
        raise


def enqueue(c, dedupe_key, title, done="", budget=None):
    """Insert, or return the existing row for this dedupe_key (no overwrite)."""
    now = time.time()
    with tx(c):
        c.execute("INSERT OR IGNORE INTO tasks(dedupe_key,title,done,budget,created,updated) VALUES(?,?,?,?,?,?)",
                  (dedupe_key, title, done, budget, now, now))
        return c.execute("SELECT * FROM tasks WHERE dedupe_key=?", (dedupe_key,)).fetchone()


def claim(c, lease=LEASE, max_attempts=3):
    """Oldest pending task, or a running one whose lease expired. attempt += 1 (use it as complete()'s token).
    Expired tasks already at max_attempts are marked failed:attempts instead. None if nothing is due."""
    now = time.time()
    with tx(c):
        c.execute("UPDATE tasks SET status='failed:attempts', lease_until=0, updated=? "
                  "WHERE status='running' AND lease_until<? AND attempt>=?", (now, now, max_attempts))
        row = c.execute("SELECT id FROM tasks WHERE status='pending' OR (status='running' AND lease_until<?) "
                        "ORDER BY id LIMIT 1", (now,)).fetchone()
        if row:
            c.execute("UPDATE tasks SET status='running', attempt=attempt+1, lease_until=?, updated=? WHERE id=?",
                      (now + lease, now, row["id"]))
            row = c.execute("SELECT * FROM tasks WHERE id=?", (row["id"],)).fetchone()
        return row


def complete(c, task_id, attempt, status, result=""):
    """Record a terminal status (passed | failed:<reason> | needs-user). attempt is the token from claim().
    False if the id is unknown or the lease was lost (re-claimed, or already terminal)."""
    if status not in TERMINAL and not status.startswith("failed:"):
        raise ValueError(f"not a terminal status: {status}")
    with tx(c):
        return c.execute("UPDATE tasks SET status=?, result=?, lease_until=0, updated=? "
                         "WHERE id=? AND attempt=? AND status='running'",
                         (status, result, time.time(), task_id, attempt)).rowcount == 1


def render_progress(c, path):
    box = {"passed": "x", "needs-user": "!"}
    out = ["# Queue progress", ""]
    for r in c.execute("SELECT * FROM tasks ORDER BY id"):
        out.append(f"- [{box.get(r['status'], '!' if r['status'].startswith('failed') else ' ')}] "
                   f"{r['title']} (`{r['dedupe_key']}`) status: {r['status']}, attempt: {r['attempt']}")
        if r["done"]:
            out.append(f"  done: {r['done']}")
        if r["result"]:
            out.append(f"  result: {r['result']}")
    Path(path).write_text("\n".join(out) + "\n")


def selftest():
    with tempfile.TemporaryDirectory() as d:
        db, root = f"{d}/queue.db", str(Path(__file__).resolve().parent.parent)
        c = connect(db)
        # (a) dedupe
        a = enqueue(c, "k1", "first")
        assert enqueue(c, "k1", "other title")["id"] == a["id"]
        assert c.execute("SELECT count(*) FROM tasks").fetchone()[0] == 1
        # (b) expired lease is re-claimed
        t = claim(c, lease=0.2); assert t["attempt"] == 1 and claim(c) is None  # still leased
        time.sleep(0.3)
        t = claim(c, lease=60); assert t["attempt"] == 2
        assert not complete(c, t["id"], 1, "passed")  # stale token rejected
        assert c.execute("SELECT status FROM tasks WHERE id=?", (t["id"],)).fetchone()[0] == "running"
        assert not complete(c, 999, 1, "passed")  # unknown id
        assert complete(c, t["id"], 2, "failed:timeout", "x")
        # attempt cap: always-crashing task is not re-claimed forever
        enqueue(c, "k5", "crasher")
        for n in (1, 2):
            assert claim(c, lease=0.1, max_attempts=2)["attempt"] == n; time.sleep(0.2)
        assert claim(c, max_attempts=2) is None
        assert c.execute("SELECT status FROM tasks WHERE dedupe_key='k5'").fetchone()[0] == "failed:attempts"
        # (c) kill -9 mid-task
        enqueue(c, "k2", "killed task")
        py = lambda code: [sys.executable, "-c", f"import sys; sys.path.insert(0,{root!r}); from harness.queue import *; {code}"]
        p = subprocess.Popen(py(f"c=connect({db!r}); t=claim(c,lease=1); print(t['id'],flush=True); time.sleep(99)"),
                             stdout=subprocess.PIPE, text=True)
        tid = int(p.stdout.readline()); p.send_signal(signal.SIGKILL); p.wait()
        assert connect(db).execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()[0] == "running"
        assert claim(c) is None  # lease not yet expired
        time.sleep(1.1)
        out = subprocess.run(py(f"c=connect({db!r}); t=claim(c); complete(c,t['id'],t['attempt'],'passed','ok'); print(t['id'],t['attempt'])"),
                             capture_output=True, text=True, check=True).stdout.split()
        assert out == [str(tid), "2"], out
        r = c.execute("SELECT status,attempt FROM tasks WHERE id=?", (tid,)).fetchone()
        assert tuple(r) == ("passed", 2), tuple(r)
        # (d) rendering
        enqueue(c, "k3", "needs a human"); t = claim(c); complete(c, t["id"], t["attempt"], "needs-user", "login")
        enqueue(c, "k4", "still pending")
        render_progress(c, f"{d}/PROGRESS.md")
        md = Path(f"{d}/PROGRESS.md").read_text()
        for r in c.execute("SELECT * FROM tasks"):
            assert r["dedupe_key"] in md and f"status: {r['status']}" in md, r["dedupe_key"]
        assert md.count("\n- [") == 5
        # tx() rolls back on error
        c2 = connect(f"{d}/q2.db")
        try:
            with tx(c2):
                c2.execute("INSERT INTO tasks(dedupe_key,title,created,updated) VALUES('r','r',0,0)")
                raise RuntimeError
        except RuntimeError:
            pass
        assert c2.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0
        # a task at max_attempts with a live lease is left alone
        enqueue(c2, "live", "live lease"); t = claim(c2, lease=60, max_attempts=1)
        assert claim(c2, max_attempts=1) is None
        assert c2.execute("SELECT status FROM tasks WHERE id=?", (t["id"],)).fetchone()[0] == "running"
    print("queue selftest OK")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--db", default=DB)
    ap.add_argument("--render", metavar="PATH", help="write PROGRESS-style markdown of all rows")
    a = ap.parse_args()
    if a.selftest:
        selftest()
    elif a.render:
        render_progress(connect(a.db), a.render)
    else:
        ap.print_help()
