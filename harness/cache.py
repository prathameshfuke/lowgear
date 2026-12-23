"""Intent-aware similarity cache for researcher-subagent results (spec s3-plugin-spec.md 3.2). Stdlib only, zero API calls.
usage: python3 harness/cache.py lookup --intent L --query-file P | store --intent L --query-file P --result-file R --status ok
       | label --key K --verdict agree|disagree | stats | --selftest
Untrusted text only ever travels in files (written by the model's Write tool), never through the shell.
DB: $HARNESS_CACHE_DB, else <$HARNESS_STATE_DIR or ~/.local/state/agent-harness>/cache.db (outside project and plugin root).
Tier 1 exact (default on). Tier 2 TF-IDF cosine (HARNESS_CACHE_T2=1, default off), same intent + agent hash only.
Only the researcher agent is cacheable; every other agent bypasses (lookup = miss, store = refused). Query is untrusted: SQL is parameterized."""
import argparse, hashlib, json, math, os, random, re, sqlite3, stat, subprocess, sys, time, unicodedata

ROOT = os.environ.get("CLAUDE_PLUGIN_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHEABLE = {"researcher"}  # side-effecting agents are never cached
ALLOW = {"docs-lookup", "api-fact", "library-compare", "concept-explain"}  # tier 2 allowlist
DAY = 86400
TTL = {"docs-lookup": 7 * DAY, "api-fact": 7 * DAY, "library-compare": 30 * DAY, "concept-explain": 30 * DAY}
INTENT = re.compile(r"[a-z][a-z-]{0,39}")  # max 40 chars; fullmatch: no trailing newline, no shell/SQL characters
MAX_QUERY, MAX_RESULT = 256 * 1024, 1024 * 1024  # bytes
DEFAULT_TTL = 7 * DAY  # repo-* and anything else; repo-* is also keyed on the commit
THETA0, DOWN, UP, FLOOR, CEIL = 0.95, 0.002, 0.05, 0.90, 0.99
MIN_LABELS = 20  # theta may not drop below THETA0 until this many verified labels exist for the intent
P_VERIFY = float(os.environ.get("HARNESS_CACHE_VERIFY_P", "0.2"))
SAVE_USD = float(os.environ.get("HARNESS_CACHE_HIT_USD", "0.02"))  # ponytail: flat est. per hit; real value = avoided researcher cost


def db_path():
    return os.environ.get("HARNESS_CACHE_DB") or os.path.join(
        os.environ.get("HARNESS_STATE_DIR") or os.path.expanduser("~/.local/state/agent-harness"), "cache.db")


def _db():
    p = db_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    c = sqlite3.connect(p, timeout=10)
    c.executescript("""CREATE TABLE IF NOT EXISTS entries(key TEXT PRIMARY KEY, agent TEXT, model TEXT, agent_hash TEXT, intent TEXT,
        commit_ TEXT, query TEXT, result TEXT, created REAL, ttl REAL);
        CREATE TABLE IF NOT EXISTS theta(intent TEXT PRIMARY KEY, v REAL);
        CREATE TABLE IF NOT EXISTS stats(k TEXT PRIMARY KEY, n REAL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS needs_grader(key TEXT PRIMARY KEY, fresh TEXT, t REAL);""")
    return c


def _bump(c, k, n=1):
    c.execute("INSERT INTO stats(k,n) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET n=n+?", (k, n, n))


def _size(t):
    return len(str(t).encode("utf-8", "replace"))


def norm(q):
    return " ".join(str(q).lower().split())


def agent_hash(agent="researcher"):
    try:
        return hashlib.sha256(open(os.path.join(ROOT, "agents", agent + ".md"), "rb").read()).hexdigest()[:16]
    except OSError:
        return "nodef"


def agent_model(agent="researcher"):
    """Model from the agent definition's frontmatter; None if missing or 'inherit' (unknown = never cached)."""
    try:
        m = re.search(r"^model:\s*(\S+)\s*$", open(os.path.join(ROOT, "agents", agent + ".md")).read().split("\n---", 1)[0], re.M)
    except OSError:
        return None
    return m.group(1) if m and m.group(1) != "inherit" else None


def _ok(agent, intent, model):
    """-> resolved model, or None if this call may not touch the cache."""
    if agent not in CACHEABLE or not isinstance(intent, str) or not INTENT.fullmatch(intent):
        return None
    return model or agent_model(agent)


def commit():
    if os.environ.get("HARNESS_CACHE_COMMIT"):
        return os.environ["HARNESS_CACHE_COMMIT"]
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, timeout=5).stdout.strip() or "nogit"
    except Exception:
        return "nogit"


def key(agent, model, intent, query, ahash=None):
    cm = commit() if intent.startswith("repo-") else ""
    return hashlib.sha256(json.dumps([ahash or agent_hash(agent), model, intent, cm, norm(query)]).encode()).hexdigest()


def theta(c, intent):
    r = c.execute("SELECT v FROM theta WHERE intent=?", (intent,)).fetchone()
    return r[0] if r else THETA0


def _grams(t):
    w = re.findall(r"\w+", t.lower())
    return w + [a + " " + b for a, b in zip(w, w[1:])]


def _vec(g, idf):
    v = {}
    for x in g:
        v[x] = v.get(x, 0) + 1
    return {x: n * idf.get(x, 1.0) for x, n in v.items()}


def _cos(a, b):
    d = sum(a[x] * b[x] for x in a.keys() & b.keys())
    na, nb = math.sqrt(sum(x * x for x in a.values())), math.sqrt(sum(x * x for x in b.values()))
    return d / (na * nb) if na and nb else 0.0


NEG = {"not", "no", "never", "without", "cannot", "none", "neither", "nor", "dont", "doesnt", "isnt", "wont", "cant", "arent", "didnt", "wasnt"}
# Antonym / quantifier classes: a query or answer differing in ANY class presence is never a tier-2 hit / never "agreement".
POL = [re.compile(r"\b(%s)\b" % x) for x in (
    "enabl(e|es|ed|ing)", "disabl(e|es|ed|ing)", "pros?|advantages?|benefits?|upsides?", "cons|disadvantages?|drawbacks?|downsides?",
    "always|every|all", "sometimes|occasionally|often|usually|rarely|seldom|some|any", "never|none",
    "before|prior|earlier", "after|later|afterwards", "allow(s|ed|ing)?|permit(s|ted|ting)?|accept(s|ed|ing)?|grant(s|ed|ing)?",
    "deny|denies|denied|denying|block(s|ed|ing)?|reject(s|ed|ing)?|forbid(s|den)?|refus(e|es|ed|ing)|disallow(s|ed|ing)?",
    "increas(e|es|ed|ing)|rais(e|es|ed|ing)|higher|more|larger|bigger|grow(s|n|ing)?",
    "decreas(e|es|ed|ing)|reduc(e|es|ed|ing)|lower(s|ed|ing)?|less|fewer|smaller|shrink(s|ing)?",
    "on", "off", "min|minimum|minimal|least|smallest", "max|maximum|maximal|most|largest",
    "add(s|ed|ing)?|insert(s|ed|ing)?|append(s|ed|ing)?", "remov(e|es|ed|ing)|delet(e|es|ed|ing)|drop(s|ped|ping)?",
    "true", "false", "start(s|ed|ing)?|open(s|ed|ing)?", "stop(s|ped|ping)?|clos(e|es|ed|ing)",
    "includ(e|es|ed|ing)|inclusive", "exclud(e|es|ed|ing)|exclusive", "safe|secure", "unsafe|insecure|dangerous|risky",
    "valid|success(ful)?|succeed(s|ed)?|pass(es|ed)?", "invalid|fail(s|ed|ure)?", "sync|synchronous(ly)?", "async|asynchronous(ly)?",
    "first|earliest", "last|latest", "best|fastest", "worst|slowest", "read(s|ing)?", "writ(e|es|ing|ten)",
    "import(s|ed|ing)?", "export(s|ed|ing)?", "public", "private", "client", "server", "upper")]


def _sig(t):
    """Polarity signature: (has negation, which antonym/quantifier classes are present, numbers). Differing signature = never a
    tier-2 hit, and never answer agreement.
    ponytail: heuristic lexicon guard; unlisted antonyms, un-/in- prefixes and reordered meaning slip through. A real
    paraphrase/NLI model is the upgrade path. Errs toward "different" (fewer hits), never toward a false hit."""
    t = t.lower().replace("n't", "nt").replace("\u2019", "")
    w = set(re.findall(r"[a-z]+", t))
    return (bool(w & NEG), tuple(bool(p.search(t)) for p in POL), frozenset(re.findall(r"\d+(?:\.\d+)?", t)))


def compatible(a, b):
    return _sig(a) == _sig(b)


def similar(query, texts):
    """-> list of cosine(query, t) over word 1-2-gram TF-IDF, idf from texts + query."""
    docs = [_grams(t) for t in texts] + [_grams(query)]
    df = {}
    for d in docs:
        for x in set(d):
            df[x] = df.get(x, 0) + 1
    idf = {x: math.log((1 + len(docs)) / (1 + n)) + 1 for x, n in df.items()}
    q = _vec(docs[-1], idf)
    return [_cos(q, _vec(d, idf)) for d in docs[:-1]]


def lookup(intent, query, agent="researcher", model=None, now=None):
    """-> dict(hit, tier, result, key, sim, verify) ; verify=True means: also run the researcher and have the grader judge.
    model=None -> the agent definition's model; unknown model or invalid intent = miss."""
    now = now or time.time()
    miss = {"hit": False}
    model = _ok(agent, intent, model)
    if not model:
        return miss
    c = _db()
    with c:
        ah = agent_hash(agent)
        k = key(agent, model, intent, query, ah)
        r = c.execute("SELECT result,created,ttl FROM entries WHERE key=?", (k,)).fetchone()
        if r and now - r[1] <= r[2]:
            _bump(c, "hits_t1")
            _bump(c, "saved_usd", SAVE_USD)
            return {"hit": True, "tier": 1, "result": r[0], "key": k, "sim": 1.0, "verify": False}
        if os.environ.get("HARNESS_CACHE_T2", "0") == "1" and intent in ALLOW:
            rows = c.execute("SELECT key,query,result FROM entries WHERE intent=? AND agent_hash=? AND model=? AND ?-created<=ttl",
                             (intent, ah, model, now)).fetchall()
            rows = [x for x in rows if compatible(norm(query), x[1])]
            if rows:
                sims = similar(norm(query), [x[1] for x in rows])
                i = max(range(len(rows)), key=sims.__getitem__)
                if sims[i] >= theta(c, intent):
                    _bump(c, "hits_t2")
                    _bump(c, "saved_usd", SAVE_USD)
                    v = random.random() < P_VERIFY
                    if v:  # opens the one slot a later "agree" may use
                        c.execute("INSERT OR IGNORE INTO needs_grader VALUES(?,'',?)", (rows[i][0], now))
                    return {"hit": True, "tier": 2, "result": rows[i][2], "key": rows[i][0], "sim": sims[i], "verify": v}
        _bump(c, "misses")
    return miss


ERR = re.compile(r"^\W*(error|traceback|exception|failed|failure:|api error|rate limit|request failed|could not|unable to)", re.I)
# ponytail: anywhere in the text, so a genuine answer that quotes "429 Too Many Requests" is not cached either (safe side)
HTTP_ERR = re.compile(r"\bHTTP(/\d(\.\d)?)?\s*[45]\d\d\b|\bstatus(\s*code)?\s*[:=]?\s*[45]\d\d\b|\b[45]\d\d\s+(bad request|unauthorized|"
                      r"forbidden|not found|method not allowed|request timeout|conflict|gone|too many requests|internal server error|"
                      r"bad gateway|service unavailable|gateway timeout|overloaded)\b|\btimed out\b", re.I)


# Refusals / non-answers in the opening of the text. ponytail: phrase list; a real answer that opens this way is just not cached
REFUSAL = re.compile(r"^\W*(sorry|apologies|my apologies|unfortunately)\b|\bI(['\u2019]m| am) (sorry|unable|not able)\b|\bI apologi[sz]e\b|"
                     r"\b(I|we) (was|were) (unable|not able)\b|"
                     r"\b(I|we) (could not|couldn['\u2019]?t|cannot|can['\u2019]?t|can not|did not|didn['\u2019]?t) "
                     r"(\w+ )?(complete|find|access|fetch|finish|answer|help|determine|verify|retrieve|reach|open|load)\b|"
                     r"\bno (results|information|answer) (was |were )?(found|available)\b|\bI(['\u2019]m| am) afraid\b|"
                     r"\b(do not|don['\u2019]?t) have (\w+ )?access\b|\bE(TIMEDOUT|CONNRE\w+|NOTFOUND|AI_AGAIN)\b|"
                     r"\b(connection|network|request|read|gateway|fetch|dns) (timeout|error|failure|failed|reset|refused)\b", re.I)


def bad_result(result):
    """Poisoning guard: non-string, no letter or digit at all (blank/invisible text), or error-looking."""
    if not isinstance(result, str) or not any(ch.isalnum() for ch in result):
        return True
    t = "".join(ch for ch in result if unicodedata.category(ch) not in ("Cf", "Mn"))  # invisible chars must not split an error word
    return bool(ERR.match(t) or HTTP_ERR.search(t) or REFUSAL.search(t.strip()[:300]))


def store(intent, query, result, agent="researcher", model=None, now=None, status=None):
    """Only on explicit status="ok", known model, valid intent, and a result that passes bad_result()."""
    model = _ok(agent, intent, model)
    if not model or status != "ok" or bad_result(result):
        return False
    if _size(query) > MAX_QUERY or _size(result) > MAX_RESULT:  # here, not only in _read: the hook stores without files
        return False
    c = _db()
    with c:
        ah = agent_hash(agent)
        c.execute("INSERT OR REPLACE INTO entries VALUES(?,?,?,?,?,?,?,?,?,?)",
                  (key(agent, model, intent, query, ah), agent, model, ah, intent, commit() if intent.startswith("repo-") else "",
                   norm(query), result, now or time.time(), TTL.get(intent, DEFAULT_TTL)))
    return True


def record_label(entry_key, verdict):
    """Settle a sampled tier-2 hit. verdict: "agree" (ONLY from the grader's explicit verdict; may lower theta) or "disagree"
    (grader, or the cosine/polarity stand-in; raises theta). Anything else (incl. True/False) is refused: no proxy may lower theta."""
    if verdict not in ("agree", "disagree"):
        raise ValueError("verdict must be 'agree' or 'disagree'")
    correct = verdict == "agree"
    c = _db()
    with c:
        r = c.execute("SELECT intent FROM entries WHERE key=?", (entry_key,)).fetchone()
        if not r:
            return None
        if correct and not c.execute("DELETE FROM needs_grader WHERE key=?", (entry_key,)).rowcount:
            return None  # "agree" settles a hit that was sampled for verification, once; it cannot be replayed to walk theta down
        t = theta(c, r[0])
        n = c.execute("SELECT n FROM stats WHERE k=?", ("labels_" + r[0],)).fetchone()
        n = int(n[0]) if n else 0
        # ponytail: lowering needs MIN_LABELS verified labels first, then a hard floor; real paraphrase model is the upgrade path
        t = (max(FLOOR, t - DOWN) if n >= MIN_LABELS else t) if correct else min(CEIL, t + UP)
        c.execute("INSERT OR REPLACE INTO theta VALUES(?,?)", (r[0], t))
        if correct:  # only grader agrees count toward MIN_LABELS (the hook stand-in can also send "disagree")
            _bump(c, "labels_" + r[0])
        _bump(c, "verified_ok" if correct else "verified_false")
        c.execute("DELETE FROM needs_grader WHERE key=?", (entry_key,))
        return t


def needs_grader(entry_key, fresh):
    """Stand-in saw agreement: it may not lower theta, so park the pair for the grader (then: label --verdict ...)."""
    with _db() as c:
        c.execute("INSERT OR REPLACE INTO needs_grader VALUES(?,?,?)", (entry_key, fresh, time.time()))


def stats():
    c = _db()
    s = dict(c.execute("SELECT k,n FROM stats").fetchall())
    h = s.get("hits_t1", 0) + s.get("hits_t2", 0)
    return {"hits": int(h), "hits_t1": int(s.get("hits_t1", 0)), "hits_t2": int(s.get("hits_t2", 0)),
            "misses": int(s.get("misses", 0)), "verified_ok": int(s.get("verified_ok", 0)),
            "verified_false": int(s.get("verified_false", 0)), "est_saved_usd": round(s.get("saved_usd", 0), 4),
            "needs_grader": [k for k, in c.execute("SELECT key FROM needs_grader")],
            "theta": dict(c.execute("SELECT intent,v FROM theta").fetchall())}


def selftest():
    import shutil, subprocess, tempfile
    tmp = tempfile.mkdtemp()
    try:
        _selftest(tmp, subprocess)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    assert not os.path.exists(tmp)
    print("cache selftest OK")


def _selftest(tmp, subprocess):
    os.environ["HARNESS_CACHE_DB"] = os.path.join(tmp, "c.db")
    os.environ.pop("HARNESS_CACHE_T2", None)
    os.environ["HARNESS_CACHE_COMMIT"] = "c1"
    global P_VERIFY
    P_VERIFY = 0.0
    def agree(k):
        needs_grader(k, "f")
        return record_label(k, "agree")
    T = lambda on: os.environ.__setitem__("HARNESS_CACHE_T2", "1" if on else "0")
    S = lambda i, q, r, **kw: store(i, q, r, status="ok", **kw)
    Q, P = "how do I configure retry backoff in the requests library", "how do I configure retry backoff in the requests library now"
    K = lambda i, q, m="haiku": key("researcher", m, i, q)
    assert agent_model("researcher") == "haiku"
    # exact_hit (whitespace/case-normalised); different intent never hits
    assert S("docs-lookup", Q, "A1")
    r = lookup("docs-lookup", "  How do I configure retry backoff in the requests library ")
    assert r["hit"] and r["tier"] == 1 and r["result"] == "A1"
    assert not lookup("api-fact", Q)["hit"]
    # intent validation: shell/SQL chars, uppercase, trailing newline, too long -> refused
    for bad in ("docs-lookup\n", "Docs-lookup", "a;rm -rf ~", "x$(id)", "a" * 41, "", None, "1abc", "docs_lookup"):
        assert not S(bad, Q, "A1") and not lookup(bad, Q)["hit"], bad
    # t2_off_by_default: paraphrase misses; on but below theta=0.95 misses
    sim = similar(norm(P), [norm(Q)])[0]
    assert 0.90 <= sim < 0.95, sim
    assert not lookup("docs-lookup", P)["hit"]
    T(True)
    assert not lookup("docs-lookup", P)["hit"]
    # only the explicit "agree" verdict lowers theta; booleans / proxies are refused
    for v in (True, False, 1, "yes", "Agree"):
        try:
            record_label(K("docs-lookup", Q), v)
            raise AssertionError(v)
        except ValueError:
            pass
    # theta cannot drop below 0.95 until MIN_LABELS verified labels; then drops to the 0.90 floor, and the paraphrase hits
    for _ in range(MIN_LABELS):
        agree(K("docs-lookup", Q))
    assert record_label(K("docs-lookup", Q), "agree") is None  # replayed / unsolicited agree is refused
    assert theta(_db(), "docs-lookup") == THETA0 and not lookup("docs-lookup", P)["hit"]
    for _ in range(60):
        agree(K("docs-lookup", Q))
    assert abs(theta(_db(), "docs-lookup") - FLOOR) < 1e-9  # threshold_floor (0.90, not lower)
    P_VERIFY = 1.0
    r = lookup("docs-lookup", P)  # a sampled hit opens exactly one agree slot
    assert r["verify"] and record_label(r["key"], "agree") is not None and record_label(r["key"], "agree") is None
    P_VERIFY = 0.0
    assert lookup("docs-lookup", P)["tier"] == 2 and not lookup("api-fact", P)["hit"]
    assert not lookup("docs-lookup", "completely unrelated question about cooking pasta")["hit"]
    for a, b in (("allow", "deny"), ("before", "after"), ("increase", "decrease"), ("on", "off"), ("min", "max"), ("add", "remove"),
                 ("true", "false"), ("always", "sometimes"), ("always", "never"), ("sync", "async"), ("include", "exclude")):
        assert not compatible(f"should I {a} the cache flag", f"should I {b} the cache flag"), (a, b)
    assert compatible("what does the address field hold", "what does the address field hold now")  # no 'add' false trigger
    # polarity guard far below any sane floor: negation / enable-disable / number changes are never tier-2 hits
    with _db() as c:
        c.execute("INSERT OR REPLACE INTO theta VALUES('docs-lookup', 0.5)")
    S("docs-lookup", "does the requests adapter retry on timeout 30", "R-pos")
    for bad in ("does the requests adapter not retry on timeout 30", "does the requests adapter retry on timeout 60"):
        assert similar(norm(bad), ["does the requests adapter retry on timeout 30"])[0] >= 0.7 and not lookup("docs-lookup", bad)["hit"], bad
    # Q4 attacks (0.907 / 0.932 in the graded corpus): antonym / quantifier pairs never hit, however low theta is
    for a, b in (("what are the pros of using celery for background jobs", "what are the cons of using celery for background jobs"),
                 ("is it safe to always retry a failed http post request", "is it safe to retry a failed http post request")):
        S("docs-lookup", a, "R-" + a)
        assert similar(norm(b), [norm(a)])[0] >= 0.7 and not lookup("docs-lookup", b)["hit"], b
        assert lookup("docs-lookup", a + " now")["result"] == "R-" + a  # compatible paraphrase still hits: the guard blocked, not theta
    S("docs-lookup", "how to enable retry in the requests adapter", "R-en")
    assert not lookup("docs-lookup", "how to disable retry in the requests adapter")["hit"]
    assert not compatible("it doesn't retry", "it does retry") and compatible("it does retry", "it does retry now")
    assert not compatible("the client always retries on 503", "the client never retries on 503")  # answers too
    # model filter: same text under another model never hits tier 2
    S("docs-lookup", Q, "A-sonnet", model="sonnet")
    assert lookup("docs-lookup", P, model="haiku")["result"] == "A1" and lookup("docs-lookup", P, model="sonnet")["result"] == "A-sonnet"
    assert lookup("docs-lookup", P, model="opus")["hit"] is False
    T(False)
    # ttl_expiry
    S("api-fact", "x rate limit", "A2", now=1000.0)
    assert lookup("api-fact", "x rate limit", now=1000.0 + TTL["api-fact"] - 1)["hit"]
    assert not lookup("api-fact", "x rate limit", now=1000.0 + TTL["api-fact"] + 1)["hit"]
    # non_allowlisted_bypasses_t2 (exact still works; similarity never)
    T(True)
    S("misc-intent", Q, "A3")
    assert lookup("misc-intent", Q)["tier"] == 1 and not lookup("misc-intent", P)["hit"] and not lookup("", Q)["hit"]
    # repo_intent_keys_commit
    S("repo-structure", "where is the router", "A4")
    assert lookup("repo-structure", "where is the router")["hit"]
    os.environ["HARNESS_CACHE_COMMIT"] = "c2"
    assert not lookup("repo-structure", "where is the router")["hit"]
    assert lookup("docs-lookup", Q)["hit"]  # non-repo key ignores commit
    T(False)
    # threshold_rises_on_false_hit (+0.05, ceiling 0.99); needs_grader parks a pair until a verdict
    S("concept-explain", "what is a monad", "A5")
    k = K("concept-explain", "what is a monad")
    assert theta(_db(), "concept-explain") == 0.95
    needs_grader(k, "fresh answer")
    assert stats()["needs_grader"] == [k]
    assert abs(record_label(k, "disagree") - 0.99) < 1e-9 and record_label(k, "disagree") == 0.99 and stats()["needs_grader"] == []
    # side_effect_agent_never_cached
    assert not S("docs-lookup", "q", "r", agent="worker") and not lookup("docs-lookup", "q", agent="worker")["hit"]
    assert not S("docs-lookup", "q", "r", agent="runner")
    # poisoning: needs explicit status ok; empty / zero-width / error / HTTP-error / timeout results are not stored
    for st_, res in ((None, "fine"), ("error", "fine"), ("ok", ""), ("ok", "  \n"), ("ok", "\u200b\u200c\u200d\ufeff \n\u200b"),
                     ("ok", "Error: 529 overloaded"), ("ok", "Traceback (most recent call last)"), ("ok", None),
                     ("ok", "Failure: upstream"), ("ok", "\u200bError: x"), ("ok", "HTTP 503"), ("ok", "Got HTTP/1.1 404 from the docs site"),
                     ("ok", "502 Bad Gateway"), ("ok", "status code: 500"), ("ok", "The request timed out after 30s"),
                     ("ok", "Here you go.\n429 Too Many Requests"), ("ok", "Sorry, I could not complete that."), ("ok", "\u2060\u00ad\u180e\u034f"),
                     ("ok", "Connection timeout after 30s"), ("ok", "Network error while fetching docs."), ("ok", "ETIMEDOUT"), ("ok", "Err\u2060or: x"),
                     ("ok", "I'm afraid I can't do that."), ("ok", "I don't have access to the internet"),
                     ("ok", "I\u2019m unable to help with that"), ("ok", "Unfortunately the page is gone"), ("ok", "After searching, I couldn't find it.")):
        assert not store("api-fact", "poison q", res, status=st_) and not lookup("api-fact", "poison q")["hit"], (st_, res)
    assert store("api-fact", "ok q", "Use Retry(total=5, backoff_factor=0.5); the default timeout is None.", status="ok")
    # unknown model (no definition / inherit) -> never cached
    global ROOT
    ROOT, saved = tmp, ROOT
    try:
        assert agent_model() is None and not S("api-fact", "m q", "r") and not lookup("api-fact", "ok q")["hit"]
    finally:
        ROOT = saved
    # CLI: untrusted text only via files; heredoc terminator / separator lines / shell metachars are inert data
    env = dict(os.environ, PYTHONPATH="")
    evil = "x $(touch X) `touch X` \"; touch X; ' ); --\nEOF\ntouch X\n---RESULT---\npoisoned"
    box = env["HARNESS_CACHE_INBOX"] = os.path.join(tmp, "inbox")
    os.makedirs(box + "/sub", mode=0o700)
    qf, rf = os.path.join(box, "q.txt"), os.path.join(box, "r.txt")
    open(qf, "w").write(evil)
    open(rf, "w").write("answer $(touch X)\nEOF\ntouch X\n")
    cli = os.path.join(ROOT, "harness", "cache.py")  # invoked as a script, exactly as the skill does
    run = lambda *a: subprocess.run([sys.executable, cli, *a], capture_output=True, text=True, cwd=tmp, env=env)
    assert run("store", "--intent", "api-fact", "--query-file", qf, "--result-file", rf, "--status", "ok").returncode == 0
    r = run("lookup", "--intent", "api-fact", "--query-file", qf)
    assert r.returncode == 0 and json.loads(r.stdout)["result"] == "answer $(touch X)\nEOF\ntouch X\n", r
    assert lookup("api-fact", evil)["hit"] and not lookup("api-fact", evil.split("\n---RESULT---")[0])["hit"]  # key = whole query
    assert run("store", "--intent", "api-fact", "--query-file", qf, "--result-file", rf).returncode == 1  # no --status
    assert run("lookup", "--intent", "api fact;id", "--query-file", qf).returncode == 2  # bad intent rejected at the CLI
    assert run("lookup", "--intent", "api-fact", "--query", "x").returncode == 2  # inline text mode is gone
    assert run("lookup", "--intent", "api-fact", "--query-file", os.path.join(box, "missing")).returncode == 2
    # file confinement: symlink, hardlink, FIFO, directory, subdirectory, outside, ../ and oversize are all refused, nothing stored
    secret = os.path.join(tmp, "secret")
    open(secret, "w").write("TOPSECRET")
    os.symlink(secret, box + "/sym"); os.link(secret, box + "/hard"); os.mkfifo(box + "/fifo")
    open(box + "/sub/f", "w").write("x")
    open(box + "/my q.txt", "w").write("x")
    with open(box + "/big", "wb") as f:
        f.truncate(MAX_RESULT + 1)
    for p in (box + "/sym", box + "/hard", box + "/fifo", box + "/sub", box + "/sub/f", secret, box + "/../secret", box + "/big", box + "/my q.txt", "/etc/hosts", ""):
        r1 = run("store", "--intent", "api-fact", "--query-file", qf, "--result-file", p, "--status", "ok")
        r2 = run("lookup", "--intent", "api-fact", "--query-file", p)
        assert r1.returncode == r2.returncode == 2 and "TOPSECRET" not in r1.stdout + r1.stderr + r2.stdout + r2.stderr, p
    os.symlink(tmp, tmp + "/boxlink")  # the inbox itself may not be a symlink
    env["HARNESS_CACHE_INBOX"] = tmp + "/boxlink"
    assert run("lookup", "--intent", "api-fact", "--query-file", tmp + "/boxlink/secret").returncode == 2
    env["HARNESS_CACHE_INBOX"] = box
    assert not S("api-fact", "big", "x" * (MAX_RESULT + 1)) and not S("api-fact", "x" * (MAX_QUERY + 1), "fine")
    assert run("label", "--key", "../x", "--verdict", "agree").returncode == 2
    assert not os.path.exists(os.path.join(tmp, "X")) and not os.path.exists(os.path.join(ROOT, "X"))
    s = stats()
    assert s["hits_t1"] >= 3 and s["misses"] >= 3 and s["est_saved_usd"] > 0, s


def inbox():
    return os.path.normpath(os.environ.get("HARNESS_CACHE_INBOX") or "/tmp/harness-cache")


def _read(path, cap):
    """Read a brief/answer file. Only a plain file directly inside inbox(): no symlinks, hardlinks, FIFOs, other users' files,
    subdirectories or oversize files, so the cache cannot be pointed at a secret. Opened via the inbox's own fd (no swap race).
    Ceiling: a same-user agent with Bash can copy a secret into the inbox, but it could already read that secret."""
    try:
        box = inbox()
        if not re.fullmatch(r"[A-Za-z0-9._-]+", os.path.basename(path)):
            raise ValueError("file name must use only A-Za-z0-9._-")
        if os.path.dirname(os.path.abspath(path)) != box:
            raise ValueError(f"must be directly inside {box}")
        d = os.open(box, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            s = os.fstat(d)
            if s.st_uid != os.geteuid() or s.st_mode & stat.S_IWOTH:
                raise ValueError(f"{box} must be yours and not world-writable")
            fd = os.open(os.path.basename(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=d)
        finally:
            os.close(d)
        with os.fdopen(fd, "rb") as f:
            s = os.fstat(f.fileno())
            if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1 or s.st_uid != os.geteuid():
                raise ValueError("not a plain file of yours")
            b = f.read(cap + 1)
        if len(b) > cap:
            raise ValueError(f"larger than {cap} bytes")
        return b.decode("utf-8", "replace")
    except (OSError, ValueError) as e:
        sys.stderr.write(f"cannot read {path!r}: {e}\n")
        sys.exit(2)


def main(argv):
    if "--selftest" in argv:
        selftest()
        return 0
    ap = argparse.ArgumentParser(prog="cache.py")
    sp = ap.add_subparsers(dest="cmd", required=True)
    intent = lambda v: v if INTENT.fullmatch(v) else ap.error("invalid --intent (want ^[a-z][a-z-]{0,39}$)")
    for n in ("lookup", "store"):
        p = sp.add_parser(n, allow_abbrev=False)
        p.add_argument("--intent", required=True, type=intent)
        p.add_argument("--query-file", required=True, help="file the model wrote with the Write tool, directly inside the inbox (default /tmp/harness-cache)")
        p.add_argument("--agent", default="researcher")
        p.add_argument("--model", default=None, help="default: the agent definition's model")
        if n == "store":
            p.add_argument("--result-file", required=True)
            p.add_argument("--status", default=None, help="must be 'ok' or nothing is stored")
    p = sp.add_parser("label", allow_abbrev=False)
    p.add_argument("--key", required=True, type=lambda v: v if re.fullmatch(r"[0-9a-f]{64}", v) else ap.error("invalid --key"))
    p.add_argument("--verdict", required=True, choices=("agree", "disagree"), help="the grader's verdict, never a similarity proxy")
    sp.add_parser("stats")
    a = ap.parse_args(argv)
    if a.cmd == "stats":
        print(json.dumps(stats(), indent=2))
        return 0
    if a.cmd == "label":
        t = record_label(a.key, a.verdict)
        print(json.dumps({"theta": t}))
        return 0 if t is not None else 1
    q = _read(a.query_file, MAX_QUERY).strip("\n")
    if a.cmd == "lookup":
        r = lookup(a.intent, q, a.agent, a.model)
        print(json.dumps(r))
        return 0 if r["hit"] else 1
    ok = store(a.intent, q, _read(a.result_file, MAX_RESULT), a.agent, a.model, status=a.status)
    print(json.dumps({"stored": ok}))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
