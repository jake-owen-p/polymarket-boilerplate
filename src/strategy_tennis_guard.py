"""Example: gate a tennis market's quote on LIVE match state.

The same two-sided reward-band quoter as ``strategy_example.py``, but bound to
ONE live tennis match. Before each re-quote it reads the match's live state
(score, server, three-valued break-point flag, tiebreak, retirement/walkover/
completed) and STANDS ASIDE -- pulls its quotes and waits -- whenever the
match is at an event-adjacent or terminal moment.

This is the concrete tennis case of the README's rule that a high reward rate
is *danger pay, not free money*: on a tennis event-market the danger is a
break point, a tiebreak, or a sudden retirement -- any of which swings or
resolves the market while your quotes rest as free options for whoever is
watching the court and you are not.

The tennis layer is OBSERVE-ONLY. It never places, prices, sizes, or directs
an order -- it only decides quote / stand-aside. Every order-safety rail still
lives in ``client.py`` (post-only, never-cross, notional caps, allow-list), so
a bug in this gate cannot exceed them; the worst it can do is quote too little.

Data source disclosure: live match state comes from the Live Tennis API, a
third-party live-tennis data feed (livetennisapi.com). This example is not
affiliated with or endorsed by Polymarket. The free keyed tier (30 req/min,
100 req/day) serves everything used here -- get a key at
https://livetennisapi.com/subscribe/free and set ``LIVETENNIS_API_KEY`` in
your ``.env``. The break-point derivation and market<->match join mirror the
maintainers' MIT reference toolkit:
https://github.com/livetennisapi/polymarket-tennis

Paper: python -m src.strategy_tennis_guard --paper --market <cond> --tennis-match <id>
Live:  python -m src.strategy_tennis_guard --live  --market <cond> --tennis-match <id> --size 20

Fail-safe: if match state can't be read, is stale, or the match is unknown,
the gate stands aside rather than quote into the dark -- the same way the
dead-man fails safe. Read SECURITY.md first, and note that continuous polling
of one match for a couple of hours approaches the free tier's 100 req/day cap;
``--poll`` sets the cadence and a busy desk wants a paid tier.
"""
import argparse
import calendar
import json
import os
import signal
import sys
import time
import urllib.request
import urllib.error

GAMMA = "https://gamma-api.polymarket.com"
LIVETENNIS = "https://api.livetennisapi.com/api/public/v1"
API_KEY_ENV = "LIVETENNIS_API_KEY"
_UA = {"User-Agent": "curl/8.7.1"}   # Polymarket blocks python's default UA

OFFSET = 0.025          # quote at mid +/- this; must be inside the band
REPRICE_EPS = 0.005     # leave resting orders alone for smaller moves
STALE_S = 90.0          # live score older than this -> stand aside


def _load_env(path=".env"):
    """Populate os.environ from a local .env (paper mode has no Venue to do
    it). Never overwrites an already-set variable."""
    if not os.path.exists(path):
        return
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


def market_info(cond):
    req = urllib.request.Request(
        f"{GAMMA}/markets?condition_ids={cond}&limit=2", headers=_UA)
    with urllib.request.urlopen(req, timeout=15) as r:
        rows = json.loads(r.read())
    m = next((x for x in rows if x.get("conditionId") == cond), None)
    if not m:
        sys.exit("market not found on Gamma")
    toks = json.loads(m.get("clobTokenIds") or "[]")
    rewards = m.get("clobRewards") or []
    return {
        "question": m.get("question"),
        "tok_yes": toks[0], "tok_no": toks[1],
        "min_size": float(m.get("rewardsMinSize") or 20),
        "max_spread": float(m.get("rewardsMaxSpread") or 3.5),
        "rate": sum(float(r.get("rewardsDailyRate") or 0) for r in rewards),
    }


def match_state(match_id, api_key):
    """One live-state read for a Live Tennis API match id. Returns the match
    object (dict) or None if the match is unknown (404). Raises on other
    transport/HTTP errors so the caller can fail safe (stand aside)."""
    req = urllib.request.Request(
        f"{LIVETENNIS}/matches/{match_id}",
        headers={**_UA, "X-API-Key": api_key})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            body = json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        if e.code == 429:
            raise RuntimeError("Live Tennis API rate limit (free tier: "
                               "30/min, 100/day) -- raise --poll") from e
        raise
    return body.get("data", body) if isinstance(body, dict) else None


def derive_break_point(score):
    """True when the current point is a break point. Conservative on nulls.

    Rule (documented behaviour of the Live Tennis API score object): a break
    point is on when the RECEIVER is at AD, or the receiver is at 40 while the
    server is at 0/15/30. Never on in a tiebreak; False whenever the server or
    the points are null (completed matches carry null points)."""
    if not score:
        return False
    if score.get("is_tiebreak"):
        return False
    server = score.get("server")
    if server not in (1, 2):
        return False
    points = score.get("points") or []
    if len(points) != 2 or points[0] is None or points[1] is None:
        return False
    receiver = str(points[1] if server == 1 else points[0])
    on_serve = str(points[0] if server == 1 else points[1])
    if receiver == "AD":
        return True
    return receiver == "40" and on_serve in ("0", "15", "30")


def _score_age_s(score, now):
    """Seconds since the score's own timestamp, or None if unparseable."""
    ts = (score or {}).get("timestamp")
    if not ts:
        return None
    text = ts.strip()
    if text.endswith("Z"):
        text = text[:-1]
    try:
        stamp = calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return None
    return max(0.0, now - stamp)


_TERMINAL_WORDS = ("retire", "walk", "w/o", "withdraw", "default",
                   "abandon", "complete")


def gate(state, now):
    """Decide quote vs stand-aside from one match-state read (observe-only).

    Returns {'stand_aside': bool, 'terminal': bool, 'reason': str}. Terminal
    means the match is over/resolving -- stop quoting for good. Non-terminal
    stand-aside means wait this tick (unknown/stale feed, break point, or
    tiebreak) and re-poll. Unknown state (None) fails safe to stand-aside."""
    if state is None:
        return {"stand_aside": True, "terminal": False,
                "reason": "match state unavailable"}

    status = str(state.get("status") or "").lower()
    event_status = state.get("event_status")
    es_low = str(event_status or "").lower()
    if (status in ("completed", "finished", "cancelled", "canceled",
                   "retired", "walkover")
            or state.get("winner") is not None
            or state.get("withdrew") is not None
            or any(w in es_low for w in _TERMINAL_WORDS)):
        label = event_status or status or "resolved"
        return {"stand_aside": True, "terminal": True,
                "reason": f"match {label}"}

    score = state.get("score") or {}
    age = _score_age_s(score, now)
    if age is None or age > STALE_S:
        shown = "no timestamp" if age is None else f"{age:.0f}s stale"
        return {"stand_aside": True, "terminal": False,
                "reason": f"live feed {shown}"}
    if derive_break_point(score):
        return {"stand_aside": True, "terminal": False,
                "reason": "break point"}
    if score.get("is_tiebreak"):
        return {"stand_aside": True, "terminal": False,
                "reason": "tiebreak"}
    return {"stand_aside": False, "terminal": False, "reason": "in play"}


def _pull_quotes(venue, orders):
    """Cancel any resting quote this strategy owns. Used on stand-aside."""
    live_ids = {o["id"] for o in venue.open_orders()}
    for side in ("yes", "no"):
        cur = orders[side]
        if cur and cur[0] in live_ids:
            venue.cancel(cur[0])
        orders[side] = None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--market", required=True, help="condition id (0x...)")
    ap.add_argument("--tennis-match", required=True, type=int,
                    dest="tennis_match", help="Live Tennis API match id")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--paper", action="store_true")
    mode.add_argument("--live", action="store_true")
    ap.add_argument("--size", type=float, default=None,
                    help="shares per side (default: rewardsMinSize)")
    ap.add_argument("--poll", type=float, default=30.0,
                    help="seconds between match-state reads (free tier is "
                         "100 req/day; keep this high for long matches)")
    a = ap.parse_args()

    _load_env()
    api_key = os.environ.get(API_KEY_ENV, "").strip()
    if not api_key:
        sys.exit(f"set {API_KEY_ENV} in your .env "
                 f"(free key: https://livetennisapi.com/subscribe/free)")

    info = market_info(a.market)
    size = a.size or info["min_size"]
    if OFFSET * 100 >= info["max_spread"]:
        sys.exit(f"OFFSET {OFFSET} is outside this market's reward band "
                 f"({info['max_spread']}c) -- it would score nothing")
    print(f"market: {info['question']}\n"
          f"reward: ${info['rate']:.0f}/day, band {info['max_spread']}c, "
          f"min size {info['min_size']:.0f}; quoting {size:.0f}/side\n"
          f"tennis: gating on match {a.tennis_match} "
          f"(observe-only), poll {a.poll:.0f}s")

    toks = (info["tok_yes"], info["tok_no"])
    if a.paper:
        from .paper import PaperVenue
        venue = PaperVenue(allowed_tokens=toks)
        deadman = None
    else:
        from .client import Venue
        from .deadman import Deadman
        venue = Venue(allowed_tokens=toks)
        print(f"balance: ${venue.balance():.2f}")
        deadman = Deadman(venue)
        deadman.start()

    orders = {"yes": None, "no": None}   # side -> (id, px)
    stop = {"flag": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.update(flag=True))
    signal.signal(signal.SIGINT, lambda *_: stop.update(flag=True))
    last_gate = None

    try:
        while not stop["flag"]:
            try:
                st = match_state(a.tennis_match, api_key)
            except Exception as e:          # transport/rate-limit -> fail safe
                print(f"match-state read failed: {e}")
                st = None
            g = gate(st, time.time())
            if g["reason"] != last_gate:
                print(f"gate: {g['reason']}")
                last_gate = g["reason"]

            if g["terminal"]:
                print("match resolved -- pulling quotes and standing down")
                break
            if g["stand_aside"]:
                _pull_quotes(venue, orders)
            else:
                mid = venue.midpoint(info["tok_yes"])
                want = {"yes": round(mid - OFFSET, 2),
                        "no": round(1 - (mid + OFFSET), 2)}
                live_ids = {o["id"] for o in venue.open_orders()}
                for side in ("yes", "no"):
                    cur = orders[side]
                    if cur and cur[0] in live_ids and \
                            abs(cur[1] - want[side]) < REPRICE_EPS:
                        continue                    # keep queue position
                    if cur and cur[0] in live_ids:
                        venue.cancel(cur[0])
                    try:
                        tok = toks[0] if side == "yes" else toks[1]
                        oid = venue.post(tok, "BUY", want[side], size)
                        orders[side] = (oid, want[side])
                        print(f"quote {side} {size:.0f} @ {want[side]}")
                    except ValueError as e:
                        print(f"rail refused {side}: {e}")

            if a.paper:
                venue.step()
            if deadman:
                deadman.beat()
            time.sleep(a.poll)
    finally:
        if deadman:
            deadman.stop()
        print("cancelling all orders...",
              "done" if venue.cancel_all() else "VERIFY MANUALLY")


if __name__ == "__main__":
    main()
