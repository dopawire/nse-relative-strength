#!/usr/bin/env python3
"""Nightly paper trader (rs_engine.autotrade) — run after the build.

    python paper_trade.py              # apply today's session, plan tomorrow, Telegram
    python paper_trade.py --dry-run    # print what it would do, save nothing
    python paper_trade.py --no-send    # save, but no Telegram message
    python paper_trade.py --reset      # start a fresh paper account (old one kept as .bak)

Private files (never in rs_data.json — that one is published), next to the
watchlist: ~/.config/nse-rs/ locally, /data in Docker (NSE_RS_PRIVATE_DIR
moves them):

    autotrade_settings.json   capital, risk %, limits — see DEFAULTS
    autotrade_ledger.json     cash, positions, orders, closed trades, equity

Each evening: the session that just closed is applied to the orders planned
the evening before and to the open positions (fills, stops, the 2R partial,
the EMA trail, time stops), then tomorrow's orders are planned from the
fresh Swing lists.  A same-evening re-run only re-plans.  Missed evenings
are caught up session by session (the stale orders count for the first one
only).
"""
import argparse
from contextlib import contextmanager
import html
import json
import os
import shutil
import sys
import tempfile

import watchlist
from rs_engine import autotrade as at
from rs_engine.config import data_path
from rs_engine.decide import stocks_from_levels
from rs_engine.events import next_events, read_events

PRIVATE_DIR = os.environ.get("NSE_RS_PRIVATE_DIR") or os.path.dirname(watchlist.WATCHLIST)
SETTINGS = os.path.join(PRIVATE_DIR, "autotrade_settings.json")
LEDGER = os.path.join(PRIVATE_DIR, "autotrade_ledger.json")
REPLAY = os.path.join(PRIVATE_DIR, "autotrade_replay.json")
LOCK_FILE = os.path.join(PRIVATE_DIR, ".autotrade.lock")
HISTORY_KEEP = 1000
EDITABLE = {"capital": (10000, 1e10), "risk_pct": (0.1, 3), "max_positions": (1, 30),
            "max_orders": (1, 30), "max_orders_mixed": (0, 30), "max_position_pct": (2, 100),
            "enabled": None}


@contextmanager
def file_lock():
    """Serialize concurrent writers (cron paper_trade.py vs web settings PUT)."""
    lock_dir = os.path.dirname(SETTINGS) or PRIVATE_DIR
    os.makedirs(lock_dir, exist_ok=True)
    lock_path = os.path.join(lock_dir, ".autotrade.lock")
    fh = open(lock_path, "w")
    try:
        try:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX)
        except ImportError:
            pass
        yield
    finally:
        fh.close()


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


_read = read_json


def _write(path, obj):
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_settings():
    s = at.settings_with_defaults(read_json(SETTINGS, {}))
    s.setdefault("enabled", True)
    return s


def save_settings(changes):
    """Merge validated user edits (the web page's form) into the settings file."""
    with file_lock():
        cur = read_json(SETTINGS, {})
        for k, v in changes.items():
            if k not in EDITABLE:
                raise ValueError(f"unknown setting {k}")
            if EDITABLE[k] is None:
                cur[k] = bool(v)
                continue
            lo, hi = EDITABLE[k]
            v = float(v)
            if not lo <= v <= hi:
                raise ValueError(f"{k} must be between {lo:g} and {hi:g}")
            cur[k] = int(v) if k.startswith("max_") or k == "capital" else v
        _write(SETTINGS, cur)
        return load_settings()


def load_ledger(S=None):
    return _read(LEDGER, None) or at.new_ledger(S or load_settings())


def inr(v, dp=0):
    """₹ in Indian grouping: 512300 → ₹5,12,300."""
    neg, v = v < 0, abs(v)
    whole, frac = f"{v:.{dp}f}".split(".") if dp else (f"{v:.0f}", "")
    if len(whole) > 3:
        head, tail, parts = whole[:-3], whole[-3:], []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        whole = ",".join(([head] if head else []) + parts) + "," + tail
    return f"{'−' if neg else ''}₹{whole}{'.' + frac if frac else ''}"


def px(v):
    return inr(v, 2 if v < 100 else 1 if v < 1000 else 0)


def load_prices():
    import build_rs
    return (build_rs.load_json_cache(build_rs.PRICE_CACHE), build_rs.load_json_cache(build_rs.HIGH_CACHE),
            build_rs.load_json_cache(build_rs.LOW_CACHE))


class Prices:
    """Lookups into the adjusted price caches as of a given session."""

    def __init__(self, closes, highs, lows, S):
        self.c, self.h, self.l, self.S = closes, highs, lows, S
        self._dates = {}

    def dates(self, sym):
        if sym not in self._dates:
            self._dates[sym] = sorted(self.c.get(sym, {}))
        return self._dates[sym]

    def bars_of(self, day):
        return lambda sym: at.bars_upto(self.c.get(sym, {}), self.h.get(sym, {}), self.l.get(sym, {}), day)

    def bar_of(self, day):
        def f(sym):
            c = self.c.get(sym, {}).get(day)
            if c is None:
                return None
            return c, self.h.get(sym, {}).get(day, c), self.l.get(sym, {}).get(day, c)
        return f

    def ema_of(self, day):
        n = self.S["trail_ema"]

        def f(sym):
            ds, ser = self.dates(sym), self.c.get(sym, {})
            vals = [ser[d] for d in ds if d <= day][-120:]
            return at.ema(vals, n) if len(vals) >= n else None
        return f

    def close_of(self, day):
        return lambda sym: self.c.get(sym, {}).get(day)


def run(data, closes, highs, lows, S, ledger, all_events=None):
    """→ (ledger, what happened: 'started' / 'stepped' / 'replanned' / 'stale')."""
    dec = data.get("decide") or {}
    asof = dec.get("asof")
    if not asof or not dec.get("regime"):
        raise SystemExit("rs_data.json has no Swing decisions — run build_rs.py first")
    stocks, _ = stocks_from_levels(data.get("levels", []))
    members = {m["s"]: m for m in stocks}
    P = Prices(closes, highs, lows, S)
    what = "replanned"
    if ledger["asof"] is None:
        ledger["start"] = asof
        what = "started"
    elif asof < ledger["asof"]:
        return ledger, "stale"
    elif asof > ledger["asof"]:
        bench = closes.get("__BENCH__") or {}
        sessions = sorted(d for d in bench if ledger["asof"] < d <= asof) or [asof]
        ev_table = read_events() if all_events is None else all_events
        ledger["events"] = []
        for day in sessions:
            day_events = next_events(ev_table, day) if ev_table else {}
            def ev_of(sym, _de=day_events):
                return _de.get(sym) or (members.get(sym) or {}).get("ev")
            at.step(ledger, day, P.bar_of(day), P.ema_of(day), ev_of, S)
            at.mark(ledger, day, P.close_of(day))
        ledger["history"] = (ledger.get("history", []) + ledger["events"])[-HISTORY_KEEP:]
        what = "stepped"
    at.plan(ledger, dec, members, P.bars_of(asof), S)
    at.mark(ledger, asof, P.close_of(asof))
    ledger["settings"] = {k: S[k] for k in ("capital", "risk_pct", "max_positions", "max_orders")}
    return ledger, what


def replay(sessions, S, caches=None):
    """The same trader over the last `sessions` sessions, from the Swing lists
    backfill_picks rebuilds for each past evening — a fresh account, nothing
    saved to the live ledger.  Past results dates aren't known, so the
    results-ahead rules can't apply (the live trader does apply them)."""
    import backfill_picks
    closes, highs, lows = caches or load_prices()
    P = Prices(closes, highs, lows, S)
    ledger, n = at.new_ledger(S), 0
    for day, recs, dec in backfill_picks.iter_days(sessions, caches=(closes, highs, lows)):
        members = {r["s"]: r for r in recs}
        if ledger["asof"] is None:
            ledger["start"] = day
        else:
            ledger["events"] = []
            at.step(ledger, day, P.bar_of(day), P.ema_of(day), lambda s: None, S)
            ledger["history"] = ledger.get("history", []) + ledger["events"]
        at.plan(ledger, dec, members, P.bars_of(day), S)
        at.mark(ledger, day, P.close_of(day))
        n += 1
        if n % 25 == 0:
            st = at.stats(ledger)
            print(f"  {day}: equity {inr(st['equity'])}, {st['trades']} trades, {st['open']} open", flush=True)
    bench = closes.get("__BENCH__") or {}
    eq = ledger["equity"]
    if eq and bench.get(eq[0][0]) and bench.get(eq[-1][0]):
        ledger["bench_ret_pct"] = round((bench[eq[-1][0]] / bench[eq[0][0]] - 1) * 100, 2)
        ledger["bench"] = [[d, round(bench[d] / bench[eq[0][0]] * ledger["capital"], 2)]
                           for d, _ in eq if d in bench]
    ledger["replay"] = True
    return ledger


def compose(ledger, S):
    """The evening message as Telegram HTML."""
    e = html.escape
    st = at.stats(ledger)
    lv = ledger.get("regime")
    mult = S["regime_mult"].get(lv, 0) if lv else 0
    word = "" if not lv else {"on": "Risk-on", "mixed": "Mixed", "off": "Risk-off"}[lv] + " — " + (
        "no new entries" if mult <= 0 else "full size" if mult >= 1 else f"{mult:g}× size")
    d = ledger["asof"]
    lines = [f"<b>🤖 Paper trader — {e(d)}</b>",
             f"Account {inr(st['equity'])} ({'+' if st['ret_pct'] >= 0 else ''}{st['ret_pct']:.1f}%) · "
             f"{st['open']} open · cash {inr(st['cash'])}"
             + (f" · {st['trades']} closed, {st['win_rate']:.0f}% won, avg {st['avg_r']:+.2f}R"
                if st["trades"] else "")]
    events = ledger.get("events", [])
    if events:
        earlier = any(x.get("date") != d for x in events)
        lines += ["", "<b>Since last plan</b>" if earlier else "<b>Today</b>"]
        for x in events:
            prefix = f"{e(x['date'])} · " if earlier and x.get("date") else ""
            if x["t"] == "buy":
                lines.append(f"✅ {prefix}Bought <b>{e(x['sym'])}</b> {x['qty']} @ {px(x['px'])} · stop {px(x['stop'])}")
            elif x["t"] == "sell":
                lines.append(f"{'💰' if x['pnl'] > 0 else '🛑'} {prefix}Sold <b>{e(x['sym'])}</b> {x['qty']} @ "
                             f"{px(x['px'])} · {e(x['reason'])} · {inr(x['pnl'])}")
            else:
                lines.append(f"⏭ {prefix}{e(x['sym'])} — {e(x['reason'])}")
    if ledger["positions"]:
        lines += ["", "<b>Holding</b>"]
        for p in ledger["positions"]:
            g = (p["last"] / p["entry"] - 1) * 100
            lines.append(f"• {e(p['sym'])} {p['qty']} @ {px(p['entry'])} → {px(p['last'])} "
                         f"({'+' if g >= 0 else ''}{g:.1f}%) · stop {px(p['stop'])}")
    lines += ["", f"<b>Orders for the next session</b> — {e(word)}"]
    if not ledger["orders"]:
        lines.append("None — " + ("the market regime says wait." if ledger.get("regime") == "off"
                                  else "no setup passes tonight."))
    for i, o in enumerate(ledger["orders"], 1):
        lines.append(f"{i}. <b>{e(o['sym'])}</b> buy above {px(o['trig'])} (limit {px(o['limit'])}) · "
                     f"stop {px(o['stop'])} · {o['qty']} sh · risk {inr(o['risk'])}"
                     + ("" if o.get("funded", True) else " · ⚠ only if cash frees up")
                     + f"\n    <i>{e(', '.join(o['why']))}</i>")
    lines += ["", "<i>Paper account — no real orders are placed.</i>"]
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="print, save nothing, send nothing")
    ap.add_argument("--no-send", action="store_true", help="save, but no Telegram message")
    ap.add_argument("--force", action="store_true", help="send even if tonight's message went out")
    ap.add_argument("--reset", action="store_true", help="start a fresh paper account")
    ap.add_argument("--replay", type=int, metavar="N",
                    help="replay the trader over the last N sessions → autotrade_replay.json")
    args = ap.parse_args()

    S = load_settings()
    if args.replay:
        led = replay(args.replay, S)
        st = at.stats(led)
        tr = led["trades"]
        print(f"replay {led['start']} → {led['asof']}: {inr(led['capital'])} → {inr(st['equity'])} "
              f"({st['ret_pct']:+.1f}%; NIFTY 500 {led.get('bench_ret_pct', 0):+.1f}%), "
              f"{st['trades']} trades, {st['win_rate'] or 0:.0f}% won, avg {st['avg_r'] or 0:+.2f}R, "
              f"max drawdown {st['max_dd_pct']:.1f}%, {st['open']} still open")
        by = {}
        for t in tr:
            by.setdefault(t["kind"], []).append(t)
        for k, ts in sorted(by.items()):
            print(f"  {k:9s} {len(ts):4d} trades  {sum(t['pnl'] for t in ts) / 1e3:+8.1f}k  "
                  f"avg {sum(t['r'] for t in ts) / len(ts):+.2f}R  won {sum(t['pnl'] > 0 for t in ts) / len(ts) * 100:.0f}%")
        rs = {}
        for t in tr:
            rs.setdefault(t["reason"], []).append(t["r"])
        for k, v in sorted(rs.items(), key=lambda x: -len(x[1])):
            print(f"  exit: {k:32s} {len(v):4d}  avg {sum(v) / len(v):+.2f}R")
        if not args.dry_run:
            _write(REPLAY, led)
            print(f"→ {REPLAY}")
        return 0
    if not S.get("enabled", True):
        print("paper trader disabled (autotrade_settings.json: enabled=false)")
        return 0
    with file_lock():
        if args.reset and os.path.exists(LEDGER) and not args.dry_run:
            shutil.copyfile(LEDGER, LEDGER + ".bak")
            os.chmod(LEDGER + ".bak", 0o600)
            os.remove(LEDGER)
            print(f"old account saved to {LEDGER}.bak")
        ledger = load_ledger(S)
        data = read_json(data_path("rs_data.json"), None)
        if not data:
            sys.exit("rs_data.json not found — run build_rs.py first")
        closes, highs, lows = load_prices()
        ledger, what = run(data, closes, highs, lows, S, ledger)
        if what == "stale":
            print(f"rs_data.json ({data['decide']['asof']}) is older than the ledger ({ledger['asof']}) — nothing to do")
            return 0
        msg = compose(ledger, S)
        if args.dry_run:
            print(msg)
            return 0
        _write(LEDGER, ledger)
        print(f"paper trader: {what} {ledger['asof']} — {len(ledger['orders'])} order(s), "
              f"{len(ledger['positions'])} open, equity {inr(at.stats(ledger)['equity'])} → {LEDGER}")
        token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
        if args.no_send or not (token and chat):
            return 0
        if ledger.get("sent") == ledger["asof"] and not args.force:
            return 0
        from send_brief import send
        send(token, chat, msg)
        ledger["sent"] = ledger["asof"]
        _write(LEDGER, ledger)
        print("paper trader: Telegram message sent")
    return 0


if __name__ == "__main__":
    sys.exit(main())
