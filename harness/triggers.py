"""Triggers: daily cron enqueue and an HMAC-signed webhook. Stdlib only. Payload text is data, never executed."""
import argparse, shlex, datetime as dt, hmac, hashlib, http.server, json, os, re, sys, tempfile, threading, time, urllib.error, urllib.request
from pathlib import Path

if not __package__:  # plain script: harness/queue.py must not shadow the stdlib
    sys.path[0] = str(Path(__file__).resolve().parent.parent)
from harness.queue import connect, enqueue  # noqa: E402

CAP, SKEW = 256 * 1024, 300  # body bytes; replay window seconds
ID_RE, NAME_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}"), re.compile(r"[A-Za-z0-9_-]{1,64}")


def enqueue_daily(c, name, title, done="", day=None):
    """One task per (name, UTC day). Re-running the same day returns the existing row."""
    if not NAME_RE.fullmatch(name):
        raise ValueError("bad name")
    day = day or dt.datetime.now(dt.timezone.utc).date().isoformat()
    return enqueue(c, f"cron-{name}-{day}", title, done)


def clean(v, n):  # text only: strip control chars (no newline injection into PROGRESS.md), cap length
    return re.sub(r"[\x00-\x1f\x7f]", " ", v)[:n]


def handle(method, headers, body, secret, db, now=None):
    """Pure core: returns (status, json-able dict). headers is a dict with lowercase keys."""
    if not secret:
        return 500, {"error": "no secret"}
    if method != "POST":
        return 405, {"error": "POST only"}
    if len(body) > CAP:
        return 413, {"error": "too large"}
    now = time.time() if now is None else now
    sig, ts = headers.get("x-signature", ""), headers.get("x-timestamp")
    # Replay window: included because it is cheap. When present the timestamp is part of the signed payload
    # (ts + "." + body) so it cannot be stripped or edited; when absent, replays are still harmless
    # because dedupe on event id makes redelivery a no-op. Optional so plain senders keep working.
    # Body-only signatures (no X-Timestamp) have no replay window; a replay is a no-op via dedupe. X-Timestamp is recommended.
    signed = body
    if ts is not None:
        try:
            if abs(now - int(ts)) > SKEW:
                return 401, {"error": "stale"}
        except ValueError:
            return 401, {"error": "bad timestamp"}
        signed = ts.encode() + b"." + body
    want = "sha256=" + hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig.encode(), want.encode()):  # bytes: str with non-ASCII would raise
        return 401, {"error": "bad signature"}
    try:
        p = json.loads(body)
    except (ValueError, RecursionError):  # UnicodeDecodeError is a ValueError
        return 400, {"error": "bad json"}
    eid = p.get("event_id") if isinstance(p, dict) else None
    if not isinstance(eid, str) or not ID_RE.fullmatch(eid):
        return 400, {"error": "missing or invalid event_id"}
    title, done = p.get("title", f"webhook {eid}"), p.get("done", "")
    if not isinstance(title, str) or not isinstance(done, str):
        return 400, {"error": "title/done must be strings"}
    try:
        c = connect(db)
        try:
            before = c.total_changes  # INSERT OR IGNORE changes nothing on a duplicate key
            row = enqueue(c, f"webhook-{eid}", clean(title, 200), clean(done, 1000))
            dup = c.total_changes == before
        finally:
            c.close()
    except Exception:  # generic body: no stack, no secret
        return 500, {"error": "internal error"}
    return 200, {"id": row["id"], "duplicate": dup}


def make_server(port, secret, db):
    if not secret:
        raise ValueError("refusing to start: empty webhook secret")

    class H(http.server.BaseHTTPRequestHandler):
        timeout = 10  # slowloris guard

        def do_POST(self):
            h = {k.lower(): v for k, v in self.headers.items()}
            cl = h.get("content-length", "")
            if "transfer-encoding" in h or not (cl.isascii() and cl.isdigit()):
                return self.send(411, {"error": "content-length required"})
            if int(cl) > CAP:  # reject before reading
                return self.send(413, {"error": "too large"})
            body = self.rfile.read(int(cl))
            if len(body) != int(cl):
                return self.send(400, {"error": "short body"})
            self.send(*handle("POST", h, body, secret, db))

        def do_GET(self): self.send(405, {"error": "POST only"})
        do_PUT = do_DELETE = do_PATCH = do_HEAD = do_GET

        def send(self, code, obj):
            out = json.dumps(obj).encode()
            self.close_connection = True
            self.send_response(code); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out))); self.end_headers()
            self.wfile.write(out)
            if code in (411, 413):  # discard what the sender is still sending, else the close resets it and the reply is lost
                end, left = time.monotonic() + 2, 8 * CAP
                self.connection.settimeout(0.2)
                try:
                    while left > 0 and time.monotonic() < end and (got := self.rfile.read1(65536)):
                        left -= len(got)
                except OSError: pass

        def log_message(self, *a): pass  # never log requests (headers carry signatures)

    return http.server.ThreadingHTTPServer(("127.0.0.1", port), H)


def serve(port, secret, db):
    make_server(port, secret, db).serve_forever()


def cron_line(db, name, title, done):
    q = shlex.quote  # title/done are user text; unquoted they inject shell into crontab
    cmd = " ".join(q(str(x)) for x in (sys.executable, "-B", Path(__file__).resolve(), "cron", "--db", Path(db).resolve(), "--", name, title, done))
    return "0 6 * * * " + cmd.replace("%", r"\%")  # cron turns a bare % into a newline


def selftest():
    evil = "x'; touch /tmp/PWNED; echo '"
    assert shlex.split(cron_line("/a b/q.db", "n", evil, "d'"))[-3:] == ["n", evil, "d'"]
    sign = lambda s, b, ts=None: "sha256=" + hmac.new(s.encode(), (f"{ts}.".encode() if ts else b"") + b, hashlib.sha256).hexdigest()
    n = lambda c: c.execute("SELECT count(*) FROM tasks").fetchone()[0]
    with tempfile.TemporaryDirectory() as d:
        db, S = f"{d}/q.db", "s3cret"
        c, post = connect(db), lambda b, sig, **h: handle("POST", {"x-signature": sig, **h}, b, S, db)
        body = json.dumps({"event_id": "e1", "title": "do thing\nevil", "done": "x" * 5000}).encode()
        st, r = post(body, sign(S, body)); assert st == 200 and not r["duplicate"] and n(c) == 1, (st, r)
        row = c.execute("SELECT * FROM tasks").fetchone()
        assert row["dedupe_key"] == "webhook-e1" and "\n" not in row["title"] and len(row["done"]) == 1000
        st, r2 = post(body, sign(S, body)); assert st == 200 and r2 == {"id": r["id"], "duplicate": True} and n(c) == 1
        b2 = json.dumps({"event_id": "e2"}).encode()
        assert post(b2, sign("wrong", b2))[0] == 401 and post(b2, "")[0] == 401 and n(c) == 1
        assert post(b2, sign(S, b2).upper())[0] == 401 and post(b2, "sha256=é")[0] == 401  # no crash on junk
        assert handle("POST", {}, b2, S, db)[0] == 401 and handle("GET", {}, b2, S, db)[0] == 405
        big = b"x" * (CAP + 1); assert post(big, sign(S, big))[0] == 413
        bad = b"{nope"; assert post(bad, sign(S, bad))[0] == 400
        for p in (b"[]", b"{}", b'{"event_id":5}', b'{"event_id":"a/b"}', b'{"event_id":"a","title":1}'):
            assert post(p, sign(S, p))[0] == 400, p
        assert n(c) == 1
        now = int(time.time())  # replay window: fresh ok, stale rejected, ts covered by signature
        assert post(b2, sign(S, b2, now), **{"x-timestamp": str(now)})[0] == 200
        assert post(b2, sign(S, b2, now - 400), **{"x-timestamp": str(now - 400)})[0] == 401
        assert post(b2, sign(S, b2, now), **{"x-timestamp": str(now + 1)})[0] == 401  # ts edited
        assert post(b2, sign(S, b2), **{"x-timestamp": str(now)})[0] == 401  # ts added to a body-only sig
        assert post(b2, sign(S, b2, now), **{"x-timestamp": "abc"})[0] == 401 and n(c) == 2
        # dup flag survives a clock stepping backwards; DB failure -> generic 500, no task
        real, ticks = time.time, iter([1000.0, 500.0, 100.0, 50.0, 10.0, 5.0, 1.0] * 5)
        time.time = lambda: next(ticks)
        try:
            for k in ("c1", "c2"):
                bk = json.dumps({"event_id": k}).encode(); st, r = post(bk, sign(S, bk), **{})
                assert st == 200 and r["duplicate"] is False, r
        finally: time.time = real
        assert n(c) == 4
        bk = json.dumps({"event_id": "z"}).encode()
        st, r = handle("POST", {"x-signature": sign(S, bk)}, bk, S, f"{d}/nodir/\0/q.db")
        assert st == 500 and r == {"error": "internal error"} and n(c) == 4
        # real socket round trip
        srv = make_server(0, S, db); threading.Thread(target=srv.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{srv.server_port}/"
        def req(b, sig, method="POST"):
            q = urllib.request.Request(url, b, {"X-Signature": sig}, method=method)
            try:
                with urllib.request.urlopen(q, timeout=5) as f: return f.status, json.load(f)
            except urllib.error.HTTPError as e: return e.code, json.load(e)
        b3 = json.dumps({"event_id": "e3", "title": "net"}).encode()
        assert req(b3, sign(S, b3))[1]["duplicate"] is False and req(b3, sign(S, b3))[1]["duplicate"] is True
        assert req(b3, "sha256=00")[0] == 401 and req(None, "", "GET")[0] == 405 and n(c) == 5
        for _ in range(20): assert req(big, sign(S, big))[0] == 413  # never a connection reset
        import socket  # a stalled client must not block other deliveries
        stall = socket.create_connection(("127.0.0.1", srv.server_port))
        stall.sendall(b"POST / HTTP/1.1\r\nContent-Length: 100\r\n\r\nab")
        t = time.time(); b4 = json.dumps({"event_id": "e4"}).encode()
        assert req(b4, sign(S, b4))[0] == 200 and time.time() - t < 2; stall.close()
        srv.shutdown()
        # cron
        q = connect(f"{d}/cron.db")
        a = enqueue_daily(q, "nightly", "t", "d", day="2026-12-20"); assert enqueue_daily(q, "nightly", "t", "d", day="2026-12-20")["id"] == a["id"] and n(q) == 1
        enqueue_daily(q, "nightly", "t", "d", day="2026-12-21"); assert n(q) == 2
        for bad_name in ("", "a b", "x\n"):
            try: enqueue_daily(q, bad_name, "t"); raise SystemExit("bad name accepted")
            except ValueError: pass
        for empty in ("", None):
            try: make_server(0, empty, db); raise SystemExit("started with empty secret")
            except ValueError: pass
    print("triggers selftest OK")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--selftest", action="store_true")
    sub = ap.add_subparsers(dest="cmd")
    cr = sub.add_parser("cron"); cr.add_argument("name"); cr.add_argument("title"); cr.add_argument("done", nargs="?", default="")
    cr.add_argument("--db", default="state/queue.db")
    sv = sub.add_parser("serve"); sv.add_argument("--port", type=int, default=8787); sv.add_argument("--db", default="state/queue.db")
    sv.add_argument("--secret-env", default="HARNESS_WEBHOOK_SECRET")
    a = ap.parse_args()
    if a.selftest:
        selftest()
    elif a.cmd == "cron":
        r = enqueue_daily(connect(a.db), a.name, a.title, a.done)
        print(f"task {r['id']} key {r['dedupe_key']}\ncrontab line (daily 06:00; key day is UTC):\n" +
              cron_line(a.db, a.name, a.title, a.done))
    elif a.cmd == "serve":
        sec = os.environ.get(a.secret_env, "")
        try:
            serve(a.port, sec, a.db)
        except ValueError as e:
            sys.exit(str(e))
    else:
        ap.print_help()
