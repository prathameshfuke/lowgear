"""Budget caps: price table (single source of truth, S1 5.3), per-task caps, loop breaker, daily cap."""
import argparse, datetime, json, tempfile, time
from pathlib import Path

DAILY = "state/daily_spend.json"  # {"YYYY-MM-DD": dollars}, UTC date
# $/MTok: (input, output, cache_read, cache_write_5m). Haiku: (<=100k prompt, >100k prompt).
PRICES = {"sonnet-5.5": (2, 10, 0.10, 2.50), "opus-5.5": (4, 20, 0.20, 5.00),
          "haiku-5.5": ((0.10, 0.50, 0.01, 0.125), (0.50, 2.50, 0.05, 0.625)),
          "gpt-5.3-codex": (1.75, 14, 0.175, 1.75)}  # Codex; cache write relation unknown, so charged at full input price
LOOP_N = 5
TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "cache_write_1h_tokens")


def cost(model, usage, status=200):
    """Dollars for one call from response usage. 4xx/5xx bill $0; unknown model raises (no default price).
    1h cache writes (usage['cache_write_1h_tokens'], optional) cost 2x input and are not part of cache_creation_input_tokens."""
    model = model.removeprefix("claude-")  # real API ids: claude-sonnet-5-5; claude-sonnet-5.5 / sonnet-5.5 also accepted
    if model.endswith("-5-5"):
        model = model[:-4] + "-5.5"
    if model not in PRICES:
        raise ValueError(f"unknown model {model!r}")
    if status >= 400:
        return 0.0
    # fail closed: counts must be real non-negative ints (no bool/float/NaN/str/negative) or the call is unbillable
    if not isinstance(usage, dict) or any(type(v) is not int or v < 0 for k, v in usage.items() if k in TOKEN_KEYS):
        raise ValueError(f"invalid usage {usage!r}")
    i, o, cr, cw = (usage.get(k, 0) for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    h = usage.get("cache_write_1h_tokens", 0)
    p = PRICES[model]
    if model == "haiku-5.5":
        p = p[1] if i + cr + cw + h > 100_000 else p[0]  # prompt length counts cache reads and writes
    return (i * p[0] + o * p[1] + cr * p[2] + cw * p[3] + h * 2 * p[0]) / 1e6


def new(max_usd, max_secs, max_turns, max_tool_timeouts=3, clock=time.monotonic):
    return dict(max_usd=max_usd, max_secs=max_secs, max_turns=max_turns, max_to=max_tool_timeouts,
                clock=clock, t0=clock(), usd=0.0, turns=0, timeouts=0, recent=[])


def check(b):
    """Terminal status if a cap is breached, else None. Order: budget, timeout, loop."""
    if b["usd"] >= b["max_usd"] or b["turns"] > b["max_turns"]:
        return "failed:budget"  # ponytail: max-turns folded into budget; give it its own reason if the queue wants one
    if b["clock"]() - b["t0"] >= b["max_secs"] or b["timeouts"] >= b["max_to"]:
        return "failed:timeout"
    if len(b["recent"]) == LOOP_N and len({json.dumps(r, sort_keys=True) for r in b["recent"]}) == 1:
        return "failed:loop"


def record_call(b, model, usage, status=200):
    b["usd"] += cost(model, usage, status)
    b["turns"] += 1
    return check(b)


def record_tool(b, name, args, timed_out=False):
    b["recent"] = (b["recent"] + [[name, args]])[-LOOP_N:]
    b["timeouts"] += timed_out
    return check(b)


def can_afford(b, model, est_tokens):
    """Pre-escalation: est_tokens = (input, output). Worst case: all input uncached; Haiku tier by input size."""
    return b["usd"] + cost(model, dict(input_tokens=est_tokens[0], output_tokens=est_tokens[1])) <= b["max_usd"]


def _today(now=None):
    return (now or datetime.datetime.now(datetime.timezone.utc)).strftime("%Y-%m-%d")


def daily_spent(path=DAILY, now=None):
    p = Path(path)
    return json.loads(p.read_text()).get(_today(now), 0.0) if p.exists() else 0.0


def daily_add(usd, path=DAILY, now=None):  # ponytail: no file lock; one runner at a time, use the queue DB if parallel
    p = Path(path)
    d = json.loads(p.read_text()) if p.exists() else {}
    d[_today(now)] = d.get(_today(now), 0.0) + usd
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(d))


def may_start(cap, path=DAILY, now=None):
    """False once today's spend >= cap: the next task is blocked before it starts."""
    return daily_spent(path, now) < cap


def selftest():
    s = dict(input_tokens=1000, output_tokens=500, cache_read_input_tokens=2000, cache_creation_input_tokens=4000)
    assert round(cost("sonnet-5.5", s), 6) == 0.0172
    assert abs(cost("opus-5.5", s) - 0.0344) < 1e-9
    assert round(cost("claude-sonnet-5-5", s), 6) == 0.0172  # real API id
    # Haiku tiers: 90k prompt vs 110k prompt (cache reads count toward length)
    lo, hi = cost("haiku-5.5", dict(input_tokens=90_000, output_tokens=1000)), cost("haiku-5.5", dict(input_tokens=10_000, cache_read_input_tokens=100_000, output_tokens=1000))
    assert abs(lo - (90_000 * 0.10 + 1000 * 0.50) / 1e6) < 1e-12 and abs(hi - (10_000 * 0.50 + 100_000 * 0.05 + 1000 * 2.50) / 1e6) < 1e-12
    assert abs(cost("haiku-5.5", dict(cache_creation_input_tokens=110_000)) - 110_000 * 0.625 / 1e6) < 1e-12
    assert abs(cost("sonnet-5.5", dict(cache_read_input_tokens=1_000_000)) - 0.10) < 1e-9
    assert abs(cost("sonnet-5.5", dict(cache_creation_input_tokens=1_000_000)) - 2.50) < 1e-9
    assert abs(cost("sonnet-5.5", dict(cache_write_1h_tokens=1_000_000)) - 4.0) < 1e-9
    assert cost("sonnet-5.5", s, status=503) == 0.0 and cost("sonnet-5.5", s, status=403) == 0.0
    for bad in (-1, 1.5, True, float("nan"), float("inf"), "5", None):
        for k in TOKEN_KEYS:
            try:
                cost("sonnet-5.5", {**s, k: bad}); raise SystemExit(f"accepted {k}={bad!r}")
            except ValueError:
                pass
    assert cost("claude-sonnet-5.5", s) == cost("sonnet-5.5", s)
    try:
        cost("claude-claude-sonnet-5-5", s); raise SystemExit("double prefix accepted")
    except ValueError:
        pass
    assert abs(cost("gpt-5.3-codex", s) - (1000 * 1.75 + 500 * 14 + 2000 * 0.175 + 4000 * 1.75) / 1e6) < 1e-12
    try:
        cost("gpt-x", s)
        raise SystemExit("unknown model accepted")
    except ValueError:
        pass
    t = [0.0]
    clk = lambda: t[0]
    b = new(1.0, 100, 50, clock=clk)
    assert record_call(b, "sonnet-5.5", s) is None
    assert record_call(b, "opus-5.5", dict(input_tokens=200_000, output_tokens=10_000)) == "failed:budget"  # $1.0+
    b = new(1.0, 100, 50, clock=clk); t[0] = 100
    assert check(b) == "failed:timeout"
    t[0] = 0; b = new(1.0, 100, 50, max_tool_timeouts=2, clock=clk)
    assert record_tool(b, "bash", {"c": "x"}, timed_out=True) is None and record_tool(b, "bash", {"c": "y"}, True) == "failed:timeout"
    b = new(1.0, 100, 50, clock=clk)
    assert [record_tool(b, "read", {"p": "a", "q": 1}) for _ in range(4)] == [None] * 4
    assert record_tool(b, "read", {"q": 1, "p": "a"}) == "failed:loop"  # 5th identical (arg order irrelevant)
    b = new(1.0, 100, 50, clock=clk)
    assert all(record_tool(b, "read", {"p": i % 2}) is None for i in range(20))  # varied calls never trip
    # pre-escalation: $0.40 left; Opus 100k in + 5k out = $0.50 -> no; 50k in + 2k out = $0.24 -> yes
    b = new(1.0, 100, 50, clock=clk); b["usd"] = 0.60
    assert not can_afford(b, "opus-5.5", (100_000, 5_000)) and can_afford(b, "opus-5.5", (50_000, 2_000))
    with tempfile.TemporaryDirectory() as d:
        f = f"{d}/s/daily.json"
        day1, day2 = (datetime.datetime(2026, 12, 20, 23, 59, tzinfo=datetime.timezone.utc), datetime.datetime(2026, 12, 21, 0, 1, tzinfo=datetime.timezone.utc))
        assert may_start(5.0, f, day1)
        daily_add(3.0, f, day1); assert may_start(5.0, f, day1)
        daily_add(2.0, f, day1); assert not may_start(5.0, f, day1)  # cap reached: next task blocked
        assert may_start(5.0, f, day2)  # new UTC day resets
    print("budget selftest OK")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--selftest", action="store_true")
    if ap.parse_args().selftest:
        selftest()
    else:
        ap.print_help()
