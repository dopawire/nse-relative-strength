"""Paper auto-trader for the Swing screens.

What you did by hand every evening — open ~250 charts, keep the best 5-15,
set an alert at each one's trigger and size the position when it fires —
done by rules, end to end:

  shortlist()  every evening, after the build: score every candidate in the
               Swing lists (the backtested tells — tight base, volume drying
               up, leading group, RS, delivery — plus how close it is to its
               trigger), drop results-ahead names, keep the best N.
  levels()     each one's entry trigger (a buy-stop just above the setup's
               high), its stop (the setup's low, capped at ~1 ADR) and a
               stop-limit ceiling so a gap-up isn't chased.
  size()       shares = risk ₹ ÷ (trigger − stop), risk = equity × risk % ×
               the regime's multiplier, capped at a share of equity per stock.
  step()       next evening, against that session's real bar: fill the orders
               whose trigger traded, stop out, at 2R move the stop to
               breakeven and trail under the 20-day EMA (optionally selling
               a part there), time out after 20 sessions that never got to
               2R, step aside before results.

Paper only: nothing here talks to a broker.  The orders it writes are the ones
a broker adapter would place (a day stop-limit buy + a stop-loss after the
fill), so the paper record is the record of the real plan.

Daily bars have no open price in the caches, so fills are conservative:
  * a buy fills at the trigger when the day's low was at or under it; when
    the whole day traded above the trigger (a gap up) it fills at the
    stop-limit ceiling, and not at all when the low was above the ceiling;
  * a stop fills at the stop, or — when the whole day traded under it (a gap
    down) — halfway through that day's range;
  * on a day that touched both the stop and the target, the stop counts;
  * the fill day's own low under the stop stops the trade out that day.
Slippage (settings["slippage_pct"]) is charged on every fill.

Everything is plain data (JSON-safe dicts); the script paper_trade.py does the
file and Telegram I/O.
"""
import math
from datetime import date as _date, timedelta as _timedelta

from rs_engine.config import CORP_ACTION_JUMP
from rs_engine.decide import (HTF_RULES, N_BREAKOUTS, N_HTF, N_IPOS, N_PULLBACKS, N_WEEKLY,
                              deliv_high, deliv_weak, htf_dry, setup_bonus, tight)

# Tuned on a one-year replay (Nov 2025 – Nov 2026, paper_trade.py --replay):
# what mattered was the regime filter (trading through Risk-off: −30%), full
# size in a Mixed market, few concentrated positions, a stop with room
# (1.5 ADR) and keeping the whole position on the 20-EMA trail instead of
# selling half at 2R — +34% vs +10% for the first, cautious settings, both
# half-years positive.  One year, ~50 trades: expect less live.
DEFAULTS = {
    "capital": 500000,          # starting paper capital, ₹
    "risk_pct": 1.0,            # % of equity risked per trade
    "regime_mult": {"on": 1.0, "mixed": 1.0, "off": 0.0},   # Risk-off: no new entries
    "max_positions": 6,         # open positions at most
    "max_orders": 8,            # tonight's shortlist (the 5-15 you picked by hand)
    "max_orders_mixed": 8,      # shortlist size in a Mixed market
    "max_position_pct": 30,     # at most this % of equity in one stock
    "stop_adr": 1.5,            # breakout / IPO / weekly stop: at most this many ADRs under the trigger
    "pullback_stop_adr": 1.5,   # pullbacks: the pullback low, at most this many ADRs
    "max_stop_pct": 15,         # skip a setup whose stop is further than this
    "max_trigger_adr": 2.0,     # skip a trigger more than this many ADRs above the close (not ready)
    "limit_buffer_pct": 1.0,    # stop-limit ceiling: pay at most trigger + this %
    "slippage_pct": 0.1,        # charged against every fill
    "target_r": 2.0,            # at this multiple of the risk: stop → breakeven, start the trail ...
    "partial": 0.0,             # ... and sell this share there (0 = keep it all; 0.5 = half)
    "trail_ema": 20,            # once armed, exit on a close under this EMA
    "max_days": 20,             # exit at the close after this many sessions without reaching target_r
    "results_days": 14,         # no entry with results due within this many days
    "exit_before_results": 2,   # sell at the close when results are this many days away
    "min_score": 0,             # skip candidates scoring under this
    "sizing": "risk",           # "risk": by the stop distance · "equal": max_position_pct each
    "progressive": False,       # size up after winning trades, down after losing ones
    "prog_window": 4,           # ... judged on the last this many closed trades
    "prog_r": 2.0,              # ... netting at least ± this many R
    "prog_up": 1.5,             # ... × size when winning
    "prog_down": 0.5,           # ... × size when losing
}

TICK = 0.05
# backtested 20-session edge vs NIFTY 500 behind the per-setup bonus:
# HTF with volume dry-up +6.8%, HTF +4.8%, weekly +3.1%, tight breakouts
# +2.4% (in setup_bonus already), all breakouts +1.6%; pullbacks are the
# slowest to work and IPO bases mostly ride the IPO market.
KIND_BONUS = {"htf": 6, "breakout": 0, "ipo": 0, "weekly": -2, "pullback": -4}
KIND_WORD = {"htf": "High tight flag", "breakout": "Breakout", "ipo": "IPO base",
             "weekly": "Weekly trend", "pullback": "Pullback"}


def settings_with_defaults(s=None):
    out = {**DEFAULTS, **(s or {})}
    out["regime_mult"] = {**DEFAULTS["regime_mult"], **((s or {}).get("regime_mult") or {})}
    return out


def tick_up(x):
    return round(math.ceil(round(x / TICK, 6)) * TICK, 2)


def tick_down(x):
    return round(math.floor(round(x / TICK, 6)) * TICK, 2)


def bars_upto(closes, highs, lows, asof, n=260):
    """[(date, close, high, low)] up to asof, oldest first; a missing high /
    low falls back to the close."""
    ds = sorted(d for d in closes if d <= asof)[-n:]
    return [(d, closes[d], highs.get(d, closes[d]), lows.get(d, closes[d])) for d in ds]


def ema(values, period):
    if not values:
        return None
    k = 2 / (period + 1)
    e = values[0]
    for v in values[1:]:
        e = v * k + e * (1 - k)
    return e


def results_within(ev, asof, days):
    """True when the stock's next board meeting is its results, within `days`
    calendar days of asof (ev = "YYYY-MM-DD Purpose", from the build)."""
    if not ev or "result" not in ev.lower():
        return False
    try:
        d = _date.fromisoformat(ev[:10])
        return 0 <= (d - _date.fromisoformat(asof)).days <= days
    except ValueError:
        return False


def exit_results_within(ev, asof, trading_days):
    """True when results fall within `trading_days` weekdays (Mon–Fri) after
    `asof` — unlike raw calendar days, Friday evening sees Monday results as
    1 trading day away instead of 3 calendar days away."""
    if not ev or "result" not in ev.lower():
        return False
    try:
        target = _date.fromisoformat(ev[:10])
        cur = _date.fromisoformat(asof)
    except ValueError:
        return False
    if target < cur:
        return False
    wd = 0
    while cur < target:
        cur += _timedelta(days=1)
        if cur.weekday() < 5:
            wd += 1
            if wd > trading_days:
                return False
    return True


# ---------------------------------------------------------------- levels

def levels(kind, m, bars, S):
    """(trigger, stop, limit, note) for one setup, or None (not tradeable
    tomorrow).  bars = bars_upto(...) as of the plan date."""
    if len(bars) < 10 or not m.get("a"):
        return None
    adr = m["a"] / 100
    close = bars[-1][1]
    last10 = bars[-10:]
    hi10, lo10 = max(b[2] for b in last10), min(b[3] for b in last10)
    cap_adr = S["stop_adr"]
    if kind in ("breakout", "weekly"):
        trig, base_low, note = hi10, lo10, "above the 10-day high"
    elif kind == "ipo":
        since = (m.get("ipo") or {}).get("d") or bars[0][0]
        post = [b for b in bars if b[0] >= since] or bars
        trig, base_low, note = max(b[2] for b in post), lo10, "above the high since listing"
    elif kind == "pullback":
        trig = bars[-1][2]
        base_low = min(b[3] for b in bars[-5:])
        cap_adr, note = S["pullback_stop_adr"], "above today's high (turning back up)"
    elif kind == "htf":
        h = m.get("htf") or {}
        if h.get("bo") is not None or not h.get("p"):   # broke out already or missing pivot
            return None
        if h.get("et") and h.get("eb") is None:
            trig, base_low, note = h["et"], h.get("es") or lo10, "early trigger: the tight range inside the flag"
        else:
            trig, base_low, note = h["p"], max(h.get("es") or 0, h["p"] * 0.92), "the pivot (pole high)"
        cap_adr = None                          # the flag's own low; size to it
    else:
        return None
    trig = tick_up(max(trig * 1.001, trig + TICK))      # a buy-stop just above the level
    stop = base_low - TICK
    if cap_adr is not None:
        stop = max(stop, trig * (1 - cap_adr * adr))
    stop = tick_down(stop)
    if not 0 < stop < trig or trig < close:
        return None
    if (trig - stop) / trig * 100 > S["max_stop_pct"]:
        return None
    if (trig - close) / close > S["max_trigger_adr"] * adr:
        return None
    limit = tick_down(trig * (1 + S["limit_buffer_pct"] / 100))
    return trig, stop, limit, note


# ------------------------------------------------------------- shortlist

def candidates(dec):
    """{sym: [kinds…]} over the tracked top of each Swing list, best kind first."""
    lists = [("htf", (dec.get("htf") or [])[:N_HTF]),
             ("breakout", (dec.get("breakouts") or [])[:N_BREAKOUTS]),
             ("ipo", (dec.get("ipos") or [])[:N_IPOS]),
             ("weekly", (dec.get("weekly") or [])[:N_WEEKLY]),
             ("pullback", (dec.get("pullbacks") or [])[:N_PULLBACKS])]
    out = {}
    for kind, syms in lists:
        for s in syms:
            out.setdefault(s, []).append(kind)
    return out


def score(kind, m, kinds, hot, dist_adr):
    """Higher = take it first.  The Swing ranking terms plus setup type,
    overlap between lists and closeness to the trigger."""
    in_lead = m.get("industry") in hot or m.get("sector") in hot
    sc = ((m.get("rr") or 85) + 10 * in_lead + setup_bonus(m) + 3 * deliv_high(m)
          - 4 * deliv_weak(m) - min(m.get("h") or 0, 25) + KIND_BONUS[kind]
          + 3 * (len(kinds) - 1) - 4 * dist_adr)
    if kind == "htf" and htf_dry(m):
        sc += 8
    return round(sc, 1)


def why(kind, m, kinds, hot):
    w = [KIND_WORD[kind]]
    if m.get("industry") in hot or m.get("sector") in hot:
        w.append("leading group")
    if tight(m):
        w.append("tight base")
    if m.get("vd") is not None and m["vd"] < 0.85:
        w.append("volume drying up")
    if kind == "htf" and htf_dry(m):
        w.append("flag volume dry-up")
    if deliv_high(m):
        w.append("high delivery")
    if len(kinds) > 1:
        w.append("also " + ", ".join(KIND_WORD[k].lower() for k in kinds if k != kind))
    return w


def shortlist(dec, members, bars_of, S, skip=()):
    """Tonight's ranked candidates with levels: [{sym, kind, trig, stop,
    limit, score, why, …}], best first, at most S["max_orders"] — none in a
    Risk-off market."""
    level = (dec.get("regime") or {}).get("level", "off")
    if S["regime_mult"].get(level, 0) <= 0:
        return []
    asof, hot = dec["asof"], set(dec.get("hot") or [])
    rows = []
    for sym, kinds in candidates(dec).items():
        m = members.get(sym)
        if not m or sym in skip or results_within(m.get("ev"), asof, S["results_days"]):
            continue
        if kinds[0] == "weekly" and not tight(m):     # weekly-only: needs a base to break
            continue
        bars = bars_of(sym)
        lv = levels(kinds[0], m, bars, S)
        if not lv:
            continue
        trig, stop, limit, note = lv
        close = bars[-1][1]
        dist = (trig - close) / close / (m["a"] / 100)
        sc = score(kinds[0], m, kinds, hot, dist)
        if sc < S["min_score"]:
            continue
        rows.append({"sym": sym, "n": m.get("n") or sym, "kind": kinds[0], "trig": trig,
                     "stop": stop, "limit": limit, "close": round(close, 2), "note": note,
                     "risk_pct": round((trig - stop) / trig * 100, 2),
                     "dist_pct": round((trig - close) / close * 100, 2),
                     "score": sc, "why": why(kinds[0], m, kinds, hot),
                     "rr": m.get("rr"), "adr": m.get("a"), "ev": m.get("ev"),
                     "industry": m.get("industry")})
    rows.sort(key=lambda r: (-r["score"], r["sym"]))
    cap = S["max_orders"] if level == "on" else min(S["max_orders"], S["max_orders_mixed"])
    return rows[:cap]


def streak_mult(ledger, S):
    """Progressive exposure (Minervini): bet more while the last few closed
    trades are making money, less while they're losing.  1.0 when off."""
    if not S.get("progressive"):
        return 1.0
    last = [t["r"] for t in ledger["trades"][-S["prog_window"]:] if t.get("r") is not None]
    if len(last) < S["prog_window"]:
        return 1.0
    tot = sum(last)
    return S["prog_up"] if tot >= S["prog_r"] else S["prog_down"] if tot <= -S["prog_r"] else 1.0


def size(row, equity, level, S, mult=1.0):
    """Shares for one order, and the ₹ it risks.

    sizing "risk":  shares = equity × risk % ÷ (trigger − stop), capped at
                    max_position_pct of equity (a wide stop → fewer shares);
    sizing "equal": every position max_position_pct of equity, whatever the
                    stop (a wide stop → more ₹ at risk)."""
    reg = S["regime_mult"].get(level, 0) * mult
    per = row["trig"] - row["stop"]
    if per <= 0 or reg <= 0:
        return 0, 0.0
    cap = int(equity * min(S["max_position_pct"] * mult, 100) / 100 // row["limit"])
    if S.get("sizing") == "equal":
        qty = int(equity * S["max_position_pct"] / 100 * reg // row["limit"])
    else:
        qty = min(int(equity * S["risk_pct"] / 100 * reg // per), cap)
    return max(qty, 0), round(qty * per, 2)


# ---------------------------------------------------------------- ledger

def new_ledger(S, start=None):
    return {"version": 1, "start": start, "capital": S["capital"], "cash": float(S["capital"]),
            "asof": None, "regime": None, "orders": [], "positions": [], "trades": [],
            "equity": [], "events": []}


def equity_of(ledger, close_of=None):
    """Cash + open positions at their last close."""
    v = ledger["cash"]
    for p in ledger["positions"]:
        px = (close_of(p["sym"]) if close_of else None) or p.get("last") or p["entry"]
        v += p["qty"] * px
    return round(v, 2)


def _slip(px, S, sell):
    return round(px * (1 - S["slippage_pct"] / 100) if sell else px * (1 + S["slippage_pct"] / 100), 2)


def _close_out(ledger, p, qty, px, day, reason, S):
    px = _slip(px, S, sell=True)
    ledger["cash"] = round(ledger["cash"] + qty * px, 2)
    pnl = round(qty * (px - p["entry"]), 2)
    p["realised"] = round(p.get("realised", 0) + pnl, 2)
    p["exit_value"] = p.get("exit_value", 0.0) + qty * px
    p["exit_qty"] = p.get("exit_qty", 0) + qty
    p["qty"] -= qty
    ev = {"t": "sell", "date": day, "sym": p["sym"], "qty": qty, "px": px, "reason": reason, "pnl": pnl}
    ledger["events"].append(ev)
    if p["qty"] <= 0:
        total = p["realised"]
        avg_exit = round(p["exit_value"] / p["exit_qty"], 2) if p["exit_qty"] else px
        ledger["trades"].append({
            "sym": p["sym"], "n": p.get("n"), "kind": p["kind"], "entry_date": p["entry_date"],
            "entry": p["entry"], "exit_date": day, "exit": avg_exit, "qty": p["qty0"],
            "pnl": total, "r": round(total / (p["qty0"] * p["r"]), 2) if p["r"] else None,
            "ret_pct": round(total / (p["qty0"] * p["entry"]) * 100, 2),
            "days": p["days"], "reason": reason})


def step(ledger, day, bar_of, ema_of, ev_of, S):
    """Apply one completed session `day` to the ledger.

    bar_of(sym) → (close, high, low) for `day` or None; ema_of(sym) → the
    trail EMA at day's close; ev_of(sym) → the stock's next event string.
    The open orders were placed for this session: they fill or expire here.
    What happened is appended to ledger["events"]."""
    # 1. positions held from before today
    for p in list(ledger["positions"]):
        bar = bar_of(p["sym"])
        if not bar:
            continue
        c, h, l = bar
        prev = p.get("last") or p["entry"]
        if prev > 0 and abs(c / prev - 1) > CORP_ACTION_JUMP:
            # unadjusted split/demerger jump — don't trigger a fake stop-out
            ledger["events"].append({"t": "skip", "date": day, "sym": p["sym"],
                                     "reason": "corporate-action jump (>40%) — stop check skipped"})
            continue
        if l <= p["stop"]:
            px = p["stop"] if h >= p["stop"] else (h + l) / 2
            _close_out(ledger, p, p["qty"], px, day,
                       "breakeven stop" if p.get("partial") else "stop", S)
        else:
            tgt = p["entry"] + S["target_r"] * p["r"]
            if not p.get("partial") and h >= tgt:
                # the target arms the trade: stop → breakeven, trail from now
                # on, and sell S["partial"] of it there (0 = keep it all)
                q = int(p["qty"] * S["partial"])
                if S["partial"] > 0:
                    q = min(max(1, q), p["qty"])
                    _close_out(ledger, p, q, max(tgt, l), day, f"{S['target_r']:g}R target", S)
                p["partial"] = True
                p["stop"] = max(p["stop"], p["entry"])
            if p["qty"] > 0:
                p["days"] += 1
                e = ema_of(p["sym"])
                if p.get("partial") and e is not None and c < e:
                    _close_out(ledger, p, p["qty"], c, day, f"close under the {S['trail_ema']}-day EMA", S)
                elif not p.get("partial") and p["days"] >= S["max_days"]:
                    _close_out(ledger, p, p["qty"], c, day, f"time stop ({S['max_days']} sessions)", S)
                elif exit_results_within(ev_of(p["sym"]), day, S["exit_before_results"]):
                    _close_out(ledger, p, p["qty"], c, day, "results ahead", S)
        if p["qty"] <= 0:
            ledger["positions"].remove(p)
        else:
            p["last"] = c
    # 2. tonight's orders from the last plan: fill or expire
    for o in ledger["orders"]:
        bar = bar_of(o["sym"])
        if not bar or bar[1] < o["trig"]:
            continue
        c, h, l = bar
        if l > o["limit"]:
            ledger["events"].append({"t": "skip", "date": day, "sym": o["sym"],
                                     "reason": f"gapped above the ₹{o['limit']:g} limit — not chased"})
            continue
        if len(ledger["positions"]) >= S["max_positions"]:
            ledger["events"].append({"t": "skip", "date": day, "sym": o["sym"], "reason": "position limit reached"})
            continue
        px = _slip(o["trig"] if l <= o["trig"] else o["limit"], S, sell=False)
        qty = min(o["qty"], int(ledger["cash"] // px))
        if qty <= 0:
            ledger["events"].append({"t": "skip", "date": day, "sym": o["sym"], "reason": "not enough cash"})
            continue
        ledger["cash"] = round(ledger["cash"] - qty * px, 2)
        p = {"sym": o["sym"], "n": o.get("n"), "kind": o["kind"], "entry_date": day, "entry": px,
             "qty": qty, "qty0": qty, "stop": o["stop"], "stop0": o["stop"], "r": round(px - o["stop"], 2),
             "partial": False, "days": 0, "last": c, "realised": 0.0}
        ledger["events"].append({"t": "buy", "date": day, "sym": o["sym"], "qty": qty, "px": px,
                                 "stop": o["stop"], "kind": o["kind"]})
        if l <= p["stop"]:                      # stopped out the day it filled
            _close_out(ledger, p, qty, p["stop"], day, "stop (same day)", S)
        else:
            p["days"] = 1
            ledger["positions"].append(p)
    ledger["orders"] = []                       # day orders: the rest expire
    ledger["asof"] = day


def plan(ledger, dec, members, bars_of, S):
    """Tonight's orders for the next session (replaces any earlier plan for
    the same evening)."""
    level = (dec.get("regime") or {}).get("level", "off")
    held = {p["sym"] for p in ledger["positions"]}
    free = S["max_positions"] - len(held)
    rows = shortlist(dec, members, bars_of, S, skip=held) if free > 0 else []
    eq = equity_of(ledger)
    mult = streak_mult(ledger, S)
    ledger["size_mult"] = mult
    orders, budget = [], ledger["cash"]
    for r in rows:
        qty, risk = size(r, eq, level, S, mult)
        if qty <= 0:
            continue
        r = {**r, "qty": qty, "risk": risk, "value": round(qty * r["trig"], 2)}
        r["funded"] = budget >= qty * r["limit"]
        if r["funded"]:
            budget -= qty * r["limit"]
        orders.append(r)
    ledger["orders"] = orders
    ledger["regime"] = level
    ledger["asof"] = dec["asof"]
    ledger["planned"] = dec["asof"]
    return orders


def mark(ledger, day, close_of):
    """Equity point for `day` (replaces a same-day point)."""
    for p in ledger["positions"]:
        c = close_of(p["sym"])
        if c:
            p["last"] = c
    eq = equity_of(ledger)
    ledger["equity"] = [e for e in ledger["equity"] if e[0] != day] + [[day, eq]]
    return eq


def stats(ledger):
    tr = ledger["trades"]
    wins = [t for t in tr if t["pnl"] > 0]
    rs = [t["r"] for t in tr if t.get("r") is not None]
    eq = ledger["equity"][-1][1] if ledger["equity"] else ledger["capital"]
    peak, dd = ledger["capital"], 0.0
    for _, v in ledger["equity"]:
        peak = max(peak, v)
        dd = max(dd, (peak - v) / peak * 100)
    open_risk = sum(max(0.0, p["qty"] * (p.get("last", p["entry"]) - p["stop"])) for p in ledger["positions"])
    return {"equity": eq, "ret_pct": round((eq / ledger["capital"] - 1) * 100, 2),
            "trades": len(tr), "win_rate": round(len(wins) / len(tr) * 100, 1) if tr else None,
            "avg_r": round(sum(rs) / len(rs), 2) if rs else None,
            "max_dd_pct": round(dd, 2), "open": len(ledger["positions"]),
            "open_risk": round(open_risk, 2), "cash": ledger["cash"]}


def by_setup(ledger):
    """Per-setup breakdown over all closed trades (avoids truncation drift)."""
    groups = {}
    for t in ledger.get("trades", []):
        groups.setdefault(t["kind"], []).append(t)
    rows = []
    for k, ts in groups.items():
        n = len(ts)
        rows.append({
            "k": k, "n": n, "pnl": round(sum(t["pnl"] for t in ts), 2),
            "r": round(sum((t.get("r") or 0) for t in ts) / n, 2),
            "won": round(sum(1 for t in ts if t["pnl"] > 0) / n, 4),
        })
    return sorted(rows, key=lambda r: -r["pnl"])
