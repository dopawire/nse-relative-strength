#!/usr/bin/env python3
"""
Build a Relative-Strength view (like RS.xlsx / image1.png) across all four NSE
classification levels (Macro, Sector, Industry, Basic Industry), equally
weighted, exported as rs_data.json for the web frontend.

Data source: Yahoo Finance chart API (free, no key, no auth).
Universe / 4-level map: nse_stock_master.csv (built straight from NSE).

Method (mirrors RS.xlsx):
  * For each constituent stock, pull daily closes from Yahoo (SYMBOL.NS).
  * Build an EQUAL-WEIGHT index per group at each level:
        each stock normalised to base-100 on the first day of the window,
        then averaged across constituents at every date.
  * Benchmark = NIFTY 500 (^CRSLDX), also normalised to base-100.
  * Relative Strength series  RS[t] = group_index[t] / bench_norm[t].
  * RS_STS%  = PERCENTRANK(RS_series, latest RS)  -> 0..100%
               (same as Excel PERCENTRANK.INC used in the sheet).
  * Sparkline = bar chart of the RS series; RS_STS% cell gets a green gradient.

The price cache grows over time: the first run pulls ~2y per symbol; each
later run only tops up the last month and appends, so daily runs are fast.

Usage:
  python3 build_rs.py            # daily run: fetch prices -> rs_data.json
  python3 build_rs.py --limit 40 # quick test on first 40 stocks
  python3 build_rs.py --refresh  # refetch full history for every symbol
  python3 build_rs.py --html-only # rebuild outputs from cached prices only (offline)
"""

import os
import io
import sys
import csv
import json
import time
import shutil
import random
import hashlib
import zipfile
import argparse
import datetime as dt
import threading
import concurrent.futures as cf
from collections import defaultdict, Counter

import requests

# ---- rs_engine: computation core (re-exported here for compatibility) ----
from rs_engine.config import (CACHE_DIR, data_path, WINDOW, FULL_RANGE,
                              APPEND_RANGE, MIN_BARS, EMA_PERIODS, BENCHMARK_NAME, BENCH_YSYM,
                              YH_WORKERS, IST, is_holiday, latest_session, standard_name,
                              standard_company)
from rs_engine.maths import (percentrank_inc, ema_flags, rs_ema_flag,
                             last_break_date, pct_off_high, adr_pct,
                             equal_weight_rs, period_return, avg_turnover_cr, index_trend,
                             setup_metrics, is_illiquid, ipo_metrics, weekly_closes, weekly_trend,
                             htf_from_series, htf_radar_from_series, listing_vsince,
                             flat_base_from_series,
                             rs_ratings)
from rs_engine.breadth import (compute_breadth, compute_macro_breadth,
                               detect_breadth_divergence)
from rs_engine.rotation import compute_rotation
from rs_engine.flows import build_flows
from rs_engine.decide import decide_from_rs_data
from rs_engine import track
from rs_engine.events import next_events, read_events
from rs_engine import nse_archive, ipos
from rs_engine.snapshot import (load_previous_snapshot, seed_from_rs_data,
                                append_snapshot, build_ipo_watch)
from rs_engine.report import write_daily_report

HERE = os.path.dirname(os.path.abspath(__file__))
MASTER_CSV   = data_path("nse_stock_master.csv")   # NSE 4-level universe
SYMBOL_CHANGES = data_path("nse_symbol_changes.csv")  # old,new,isin,date
CAP_CLASSES  = data_path("nse_cap_classes.csv")       # symbol,cap (Large/Mid/Small)
NO_CAP_SESSIONS = 20       # not in a size index and < 1 month of trading: no class yet

# Cache file locations (CACHE_DIR itself lives in rs_engine.config).
PRICE_CACHE  = os.path.join(CACHE_DIR, ".yh_price_cache.json")   # {sym: {date: close}}
HIGH_CACHE   = os.path.join(CACHE_DIR, ".yh_high_cache.json")    # {sym: {date: intraday high}}
LOW_CACHE    = os.path.join(CACHE_DIR, ".yh_low_cache.json")     # {sym: {date: intraday low}}
PROVENANCE   = os.path.join(CACHE_DIR, ".yh_provenance.json")    # {date: source} for non-Yahoo bars
VOLUME_CACHE = os.path.join(CACHE_DIR, ".yh_volume_cache.json")   # {sym: {date: shares traded}}
OFFICIAL_FILLS = os.path.join(CACHE_DIR, ".nse_official_fills.json")
# {sym: {date: [close, high, low, ref_date, ref_official_close]}} — bars filled
# from the NSE bhavcopy, re-scaled to Yahoo's adjusted series every run
BUILD_LOCK   = os.path.join(CACHE_DIR, ".build.lock")
RS_DATA_JSON = data_path("rs_data.json")


def migrate_legacy_caches():
    """MOVE in-repo caches (old NTFS location) into CACHE_DIR once."""
    for name in (".yh_price_cache.json", ".yh_high_cache.json",
                 ".yh_low_cache.json", ".yh_provenance.json"):
        dst = os.path.join(CACHE_DIR, name)
        src = os.path.join(HERE, name)
        if not os.path.exists(dst) and os.path.exists(src):
            shutil.copy(src, dst)
            os.remove(src)               # single source of truth — no divergence
            print(f"Migrated {name} → {CACHE_DIR}")


migrate_legacy_caches()

# Yahoo Finance chart API (free, no key). NSE cash symbols use the ".NS" suffix.
YH_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range={rng}&interval=1d"
YH_HEADERS = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
              "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36")}

LEVELS = [("macro", "Macro"), ("sector", "Sector"),
          ("industry", "Industry"), ("basic", "Basic Industry")]


# --------------------------------------------------------------------------- #
#  Setup helpers
# --------------------------------------------------------------------------- #
def read_universe():
    """Return list of dicts {name, sym, macro, sector, industry, basic}.

    Source: nse_stock_master.csv (symbol,company,series,isin,macro,sector,
    industry,basicIndustry) — built directly from NSE.
    """
    rows = []
    with open(MASTER_CSV, newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            sym = (r.get("symbol") or "").strip().upper()
            if not sym:
                continue
            rows.append({
                "name":     standard_company(r.get("company") or sym),
                "sym":      sym,
                "macro":    (r.get("macro") or "").strip(),
                "sector":   (r.get("sector") or "").strip(),
                "industry": (r.get("industry") or "").strip(),
                "basic":    (r.get("basicIndustry") or "").strip(),
            })

    # One spelling per name (refresh_classification.py already writes them
    # this way; this guards hand edits): an all-caps outlier such as
    # "HEALTHCARE" would otherwise split into a phantom second group.
    for r in rows:
        for key in ("macro", "sector", "industry", "basic"):
            r[key] = standard_name(r[key])
    return rows


def read_cap_classes():
    """{symbol: "Large" | "Mid" | "Small"} from NSE's NIFTY 100 / Midcap 150 /
    Smallcap 250 lists (refresh_classification.py keeps them current)."""
    if not os.path.exists(CAP_CLASSES):
        return {}
    with open(CAP_CLASSES, newline="", encoding="utf-8") as fh:
        return {r["symbol"].strip().upper(): r["cap"].strip() for r in csv.DictReader(fh)}


def cap_class(sym, caps, n_sessions):
    """Size class: an index member's class (NIFTY 100 / Midcap 150 / Smallcap
    250); any other stock with over a month of trading is Micro; under a
    month there is no class yet ("New", shown as "No market cap") — a fresh
    IPO can be any size, and such a stock can't be a 1-month gainer anyway."""
    if sym in caps:
        return caps[sym]
    return "Micro" if n_sessions > NO_CAP_SESSIONS else "New"


def read_ipos(changes=None):
    """nse_ipos.csv keyed by today's symbol (an IPO renamed since listing
    follows its rename)."""
    out = ipos.read()
    for old, new in changes if changes is not None else read_symbol_changes():
        if old in out and new not in out:
            out[new] = out.pop(old)
    return out


def read_symbol_changes():
    """NSE symbol renames recorded by refresh_classification.py, in file
    (chronological) order: [(old, new), ...]."""
    if not os.path.exists(SYMBOL_CHANGES):
        return []
    with open(SYMBOL_CHANGES, newline="", encoding="utf-8") as fh:
        return [((r.get("old") or "").strip().upper(), (r.get("new") or "").strip().upper())
                for r in csv.DictReader(fh) if r.get("old") and r.get("new")]


def stitch_renamed(stores, changes):
    """Prepend a renamed stock's pre-rename history (old symbol) to its new
    symbol in each {sym: {date: value}} store — Yahoo often starts the new
    ticker on the rename day, which would otherwise make an old company look
    like a fresh listing.  Only dates before the new series begins are added.
    Returns the number of bars added."""
    added = 0
    for old, new in changes:
        for store in stores:
            src, dst = store.get(old), store.get(new)
            if not src or not dst:
                continue
            first = min(dst)
            for d, v in src.items():
                if d < first:
                    dst[d] = v
                    added += 1
    return added


# --------------------------------------------------------------------------- #
#  Yahoo Finance historical fetch
# --------------------------------------------------------------------------- #
_tls = threading.local()


def write_json_atomic(path, obj):
    """Write JSON via tmp + os.replace so a crash mid-write (kill, power loss,
    disk hiccup) can never leave a truncated/corrupt cache behind."""
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(obj, fh)
    os.replace(tmp, path)


def load_json_cache(path):
    """Load a JSON cache, surviving corruption: warn + return {} instead of
    crashing the whole build. The affected data is refetched on the next run."""
    if not os.path.exists(path):
        return {}
    try:
        with open(path) as fh:
            return json.load(fh)
    except (json.JSONDecodeError, OSError) as e:
        print(f"WARNING: {path} is corrupt ({type(e).__name__}) — starting that "
              f"cache fresh; its data will be refetched.")
        return {}


def _session():
    """One requests.Session per worker thread (keep-alive, thread-safe)."""
    s = getattr(_tls, "s", None)
    if s is None:
        s = requests.Session()
        s.headers.update(YH_HEADERS)
        _tls.s = s
    return s


def yahoo_closes(ysym, rng, volumes=None):
    """Fetch a Yahoo ticker over `rng`. Returns (closes, highs, lows, err), each a
    {date: value} map. Highs feed the 52-week metric; highs+lows feed ADR%.
    `volumes` (a dict) also receives {date: shares traded} from the same reply.

    Only COMPLETED sessions: during market hours Yahoo's daily chart carries
    today's live bar (close = the current price) — it is dropped until the
    session has settled (config.latest_session: today from 16:00 IST), so a
    build run before the close never mixes an unfinished day into the data."""
    url = YH_URL.format(sym=requests.utils.quote(ysym), rng=rng)
    for attempt in range(4):
        try:
            r = _session().get(url, timeout=25)
        except requests.RequestException:
            time.sleep(0.8 * (attempt + 1) + random.random())
            continue
        if r.status_code == 429:                      # rate-limited: back off
            time.sleep(1.5 * (attempt + 1) + random.random())
            continue
        if r.status_code != 200:
            return None, None, None, f"HTTP {r.status_code}"
        try:
            res = (r.json().get("chart") or {}).get("result")
        except ValueError:
            return None, None, None, "bad-json"
        if not res:
            return None, None, None, "empty"
        res = res[0]
        ts = res.get("timestamp") or []
        quote = ((res.get("indicators") or {}).get("quote") or [{}])[0]
        cl = quote.get("close") or []
        hg = quote.get("high") or []
        lw = quote.get("low") or []
        vl = quote.get("volume") or []
        out, hi, lo = {}, {}, {}
        done = latest_session()
        for i, (t, c) in enumerate(zip(ts, cl)):
            if c is None:
                continue
            day = dt.datetime.fromtimestamp(int(t), IST).strftime("%Y-%m-%d")
            if day > done:
                continue                              # today, still trading
            out[day] = float(c)
            h = hg[i] if i < len(hg) else None
            lwv = lw[i] if i < len(lw) else None
            hi[day] = float(h) if h is not None else float(c)
            lo[day] = float(lwv) if lwv is not None else float(c)
            if volumes is not None and i < len(vl) and vl[i] is not None:
                volumes[day] = int(vl[i])
        return (out, hi, lo, None) if out else (None, None, None, "empty")
    return None, None, None, "rate-limited"


INTRA_URL = ("https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
             "?range=5d&interval=5m")


def intraday_day(ysym, day):
    """Return (close, high, low) for `day` (ISO) from Yahoo 5-minute bars, or
    None.  Used to repair days whose DAILY bar is null while intraday bars
    exist (Yahoo's recurring gap pattern — Aug 28 2026, Jul 28 2026, ...).
    close = last bar of the day; high/low = intraday extremes (exact)."""
    try:
        r = _session().get(INTRA_URL.format(sym=requests.utils.quote(ysym)),
                           timeout=25)
        if r.status_code != 200:
            return None
        res = (r.json().get("chart") or {}).get("result")
        if not res:
            return None
        res = res[0]
        ts = res.get("timestamp") or []
        quote = ((res.get("indicators") or {}).get("quote") or [{}])[0]
        cl, hg, lw = (quote.get("close") or [], quote.get("high") or [],
                      quote.get("low") or [])
    except (requests.RequestException, ValueError, KeyError):
        return None
    bars = []
    for i, t in enumerate(ts):
        d = dt.datetime.fromtimestamp(int(t), IST).strftime("%Y-%m-%d")
        if d == day and i < len(cl) and cl[i] is not None:
            bars.append((cl[i],
                         hg[i] if i < len(hg) and hg[i] is not None else cl[i],
                         lw[i] if i < len(lw) and lw[i] is not None else cl[i]))
    if not bars:
        return None
    return (bars[-1][0],
            max(b[1] for b in bars),
            min(b[2] for b in bars))


def fetch_prices(universe, cache, highs, lows, fast=False, volumes=None):
    """Fetch daily closes + intraday highs/lows for every symbol + benchmark into
    `cache` ({sym:{date:close}}), `highs` and `lows`, benchmark under '__BENCH__'.

    By DEFAULT every run re-pulls the full FULL_RANGE window for every symbol, so any
    value Yahoo has since revised (splits, late corrections, back-filled gaps) is
    picked up and the output is reproducible. Runtime is dominated by the ~2.4k HTTP
    requests, not payload size, so this costs little over a top-up.

    `fast=True` restores the old incremental append (symbols already holding
    >= MIN_BARS of close AND high AND low history only pull APPEND_RANGE). That is
    quicker but leaves historical data un-revalidated, which silently drifts the
    market-breadth oscillator between runs."""
    def plan(sym):
        if not fast:
            return FULL_RANGE        # default: re-pull the whole window every run
        cl, hg, lw = cache.get(sym), highs.get(sym), lows.get(sym)
        need_full = (not cl or len(cl) < MIN_BARS
                     or not hg or len(hg) < MIN_BARS
                     or not lw or len(lw) < MIN_BARS)
        return FULL_RANGE if need_full else APPEND_RANGE

    jobs = [("__BENCH__", BENCH_YSYM)] + [(u["sym"], u["sym"] + ".NS") for u in universe]
    done = ok = 0
    miss = []
    total = len(jobs)

    def work(item):
        key, ysym = item
        vol = {}
        data, hi, lo, err = yahoo_closes(ysym, plan(key), vol)
        return key, data, hi, lo, vol, err

    def flush():
        for path, obj in ((PRICE_CACHE, cache), (HIGH_CACHE, highs), (LOW_CACHE, lows)):
            write_json_atomic(path, obj)
        if volumes is not None:
            write_json_atomic(VOLUME_CACHE, volumes)

    with cf.ThreadPoolExecutor(max_workers=YH_WORKERS) as ex:
        for key, data, hi, lo, vol, err in ex.map(work, jobs):
            done += 1
            if data:
                cache.setdefault(key, {}).update(data)   # merge/append
                if hi:
                    highs.setdefault(key, {}).update(hi)
                if lo:
                    lows.setdefault(key, {}).update(lo)
                if vol and volumes is not None:
                    volumes.setdefault(key, {}).update(vol)
                ok += 1
            else:
                miss.append((key, err))
            if done % 200 == 0:
                print(f"  {done}/{total} fetched ...")
                flush()
    flush()
    return ok, miss


# --------------------------------------------------------------------------- #
#  NSE official EOD bhavcopy (authoritative closes; Indian IPs only)
# --------------------------------------------------------------------------- #
def fetch_bhavcopy(day):
    """NSE's official end-of-day bhavcopy for one day → {SYMBOL: {close, high,
    low}}.  This is the AUTHORITATIVE closing price series (better than
    Yahoo's).  Geo-restricted to Indian IPs — returns None when blocked.
    Two URL generations are tried (current + legacy naming)."""
    d = dt.date.fromisoformat(day)
    ymd = d.strftime("%Y%m%d")
    mon = d.strftime("%b").upper()
    urls = [
        f"https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{ymd}_F_0000.csv.zip",
        f"https://nsearchives.nseindia.com/content/historical/EQUITIES/"
        f"{d.year}/{mon}/cm{d.day:02d}{mon}{d.year}bhav.csv.zip",
    ]
    for url in urls:
        try:
            r = _session().get(url, timeout=30)
            if r.status_code != 200:
                continue
            z = zipfile.ZipFile(io.BytesIO(r.content))
            name = z.namelist()[0]
            rows = csv.DictReader(
                io.StringIO(z.read(name).decode("utf-8-sig", "ignore")))

            def fnum(row, *keys):
                for k in keys:
                    v = row.get(k)
                    if v not in (None, ""):
                        try:
                            return float(str(v).replace(",", ""))
                        except ValueError:
                            continue
                return None

            out = {}
            for row in rows:
                sym = (row.get("SYMBOL") or row.get("TckrSymb") or "").strip()
                if not sym:
                    continue
                # modern schema tags instruments; legacy uses the SERIES column
                instr = (row.get("FinInstrmTp") or "").strip()
                if instr and instr != "STK":
                    continue                   # skip ETFs, bonds, options, ...
                series = (row.get("SERIES") or row.get("SctySrs") or "").strip()
                if series and series not in ("EQ", "BE", "BZ", "SM", "ST"):
                    continue                   # skip debt/ETF/other segments
                c = fnum(row, "CLOSE_PRICE", "CLOSE", "ClsPric")
                if c is None or c <= 0:
                    continue
                if sym in out and series != "EQ":
                    continue                   # prefer the EQ row on duplicates
                out[sym] = {"close": c,
                            "high": fnum(row, "HIGH_PRICE", "HIGH", "HghPric") or c,
                            "low": fnum(row, "LOW_PRICE", "LOW", "LwPric") or c}
            return out if out else None
        except Exception:
            continue
    return None


def fetch_bhav_indices(day):
    """NSE's all-indices closing CSV for one day → {"Nifty 500": 23528.55, ...}.
    Geo-restricted to Indian IPs — returns None when blocked."""
    d = dt.date.fromisoformat(day)
    url = (f"https://nsearchives.nseindia.com/content/indices/"
           f"ind_close_all_{d.day:02d}{d.month:02d}{d.year}.csv")
    try:
        r = _session().get(url, timeout=30)
        if r.status_code != 200:
            return None
        out = {}
        for row in csv.DictReader(io.StringIO(r.text)):
            name = (row.get("Index Name") or "").strip()
            try:
                out[name] = float(
                    str(row.get("Closing Index Value") or "").replace(",", ""))
            except ValueError:
                continue
        return out if out else None
    except Exception:
        return None


def purge_flat_carries(cache, highs, lows, have):
    """Yahoo re-serves stale flat carries on some outage days (e.g. 2025-03-18:
    thousands of bars equal to the previous close while the index moved
    +1.8% — a data-pipeline failure day).  For any date where >90% of the
    bars are flat duplicates, drop the flat bars so they can't distort
    EMA/ADR metrics; genuine movers on the day are kept.  Returns purged dates."""
    fake = fake_flat_days(cache, have)
    removed = Counter()
    for s in have:
        ser = cache.get(s, {})
        ds = sorted(ser)
        for a, b in zip(ds, ds[1:]):
            if b in fake and ser[b] == ser[a]:     # flat vs the PREVIOUS bar
                del ser[b]
                highs.get(s, {}).pop(b, None)
                lows.get(s, {}).pop(b, None)
                removed[b] += 1
    purged = sorted(removed)
    if purged:
        write_json_atomic(PRICE_CACHE, cache)
        write_json_atomic(HIGH_CACHE, highs)
        write_json_atomic(LOW_CACHE, lows)
        print(f"Purged flat Yahoo carry-bars on {len(purged)} day(s): {purged}")
    return purged


def purge_off_session(cache, highs, lows, volumes, syms, sessions):
    """Drop stock bars on days that aren't market sessions — Yahoo's
    carry-forward bars on holidays (1-May, 28-May, 26-Jun, 14-Sep-2026) and
    the Sunday Muhurat hour.  An extra bar shifts a stock's 1W / 1M / 3M
    window by a day and nudges its EMAs.  `sessions` = the benchmark's
    dates after gap-filling (a day ≥ half the stocks traded is in it).
    → {sym: n_dropped}."""
    first = min(sessions) if sessions else None
    out = {}
    for s in syms:
        bad = [d for d in cache.get(s, {}) if d not in sessions and first and d >= first]
        if not bad:
            continue
        for st in (cache, highs, lows, volumes):
            v = st.get(s)
            if v:
                for d in bad:
                    v.pop(d, None)
        out[s] = len(bad)
    return out


def repair_intraday_gap(cache, highs, lows, have, thresh, today=None, prov=None):
    """Yahoo occasionally serves null DAILY bars for sessions the market was
    open, while its intraday bars exist (Aug 28 2026 — whole market; Jul 28 —
    indices only).  For each candidate weekday that lacks broad stock coverage
    (strictly PAST days — never a session in progress), repair every missing
    symbol.  Source priority: (1) NSE official bhavcopy (authoritative, Indian
    IPs) → (2) Yahoo 5-minute bars.  Also self-heals bogus benchmark bars
    (deviates >1% from the real close).  `prov` (optional dict) is tagged with
    {date: source}.  Returns the list of repaired dates."""
    if today is None:
        today = dt.datetime.now(IST).date()
    bench = cache.get("__BENCH__", {})
    if not bench:
        return []
    # Candidates: weekdays after the last bench date, plus recent bench dates
    # whose stock coverage is thin (a stale/wrong bench bar must not silently
    # hide a gap).
    candidates = []
    d = dt.date.fromisoformat(max(bench)) + dt.timedelta(days=1)
    while d < today:
        if d.weekday() < 5:
            candidates.append(d.isoformat())
        d += dt.timedelta(days=1)
    for day in sorted(bench)[-7:]:
        if day not in candidates:
            candidates.append(day)
    repaired = []
    fills = None
    fills_dirty = False
    for day in candidates:
        if not (dt.date.fromisoformat(day) < today):
            continue                       # never a session in progress
        if is_holiday(day):
            continue                       # official NSE holiday
        cov = sum(1 for s in have if day in cache.get(s, {}))
        bench_missing = day not in bench
        if cov >= thresh and not bench_missing:
            continue                       # healthy day — nothing to do

        # (1) NSE bhavcopy: one fetch covers the whole day, official prices
        bhav = fetch_bhavcopy(day)
        if bhav:
            bench_val = None
            idx = fetch_bhav_indices(day) or {}
            for k, v in idx.items():
                if k.strip().lower() == BENCHMARK_NAME.lower():
                    bench_val = v
                    break
            filled = 0
            if bench_val and (bench_missing or abs(bench[day] / bench_val - 1) > 0.01):
                cache["__BENCH__"][day] = bench_val
                filled += 1
            # stock bars: recorded + applied split/bonus-scaled (raw bhavcopy
            # prices don't match Yahoo's adjusted history)
            if fills is None:
                fills = load_json_cache(OFFICIAL_FILLS)
            n_rec = record_official_bars(
                cache, day, [s for s in have if day not in cache.get(s, {})], fills,
                bhavcopy_memo({day: bhav}))
            if n_rec:
                fills_dirty = True
                filled += n_rec
            if filled:
                repaired.append(day)
                if prov is not None:
                    prov[day] = "bhavcopy"
                print(f"Repaired {day} from NSE bhavcopy: {filled} symbols.")
                continue

        # (2) fallback: Yahoo 5m intraday bars
        probe = (intraday_day(BENCH_YSYM, day)
                 or (intraday_day(have[0] + ".NS", day) if have else None))
        if probe is None:
            continue                       # holiday, or no intraday bars at all
        i_close = probe[0]
        jobs = []
        if bench_missing or abs(bench[day] / i_close - 1) > 0.01:
            jobs.append(("__BENCH__", BENCH_YSYM))
        jobs += [(s, s + ".NS") for s in have if day not in cache.get(s, {})]
        filled = 0
        for key, ysym in jobs:
            bar = intraday_day(ysym, day)
            if not bar:
                continue
            c, h, lwv = bar
            cache.setdefault(key, {})[day] = c
            highs.setdefault(key, {})[day] = h
            lows.setdefault(key, {})[day] = lwv
            filled += 1
        if filled:
            repaired.append(day)
            if prov is not None:
                prov[day] = "intraday"
            print(f"Repaired {day} from intraday bars: {filled} symbols "
                  f"(Yahoo daily bars were null).")
    if fills_dirty and fills is not None:
        apply_official_bars(cache, highs, lows, fills)
        write_json_atomic(OFFICIAL_FILLS, fills)
    if repaired:
        write_json_atomic(PRICE_CACHE, cache)
        write_json_atomic(HIGH_CACHE, highs)
        write_json_atomic(LOW_CACHE, lows)
    return repaired


def bhavcopy_memo(seed=None):
    """bhav_for(day) → fetch_bhavcopy(day), downloading each day once per run."""
    memo = dict(seed or {})

    def bhav_for(day):
        if day not in memo:
            memo[day] = fetch_bhavcopy(day)
        return memo[day]
    return bhav_for


def record_official_bars(cache, day, syms, fills, bhav_for):
    """Record NSE bhavcopy bars for `syms` on `day` into `fills`, each with a
    reference day on which Yahoo also has a close.  The bhavcopy is RAW while
    Yahoo's history is split/bonus-ADJUSTED (HDFCBANK: 1710 vs 855), so a bar
    is only usable scaled by yahoo/official on the reference day — see
    apply_official_bars.  `bhav_for(day)` returns a (memoised) bhavcopy.
    Returns how many were recorded."""
    bhav = bhav_for(day)
    if not bhav:
        return 0
    n = 0
    for s in syms:
        row, ser = bhav.get(s), cache.get(s, {})
        if not row:
            continue                           # genuinely not traded (suspension)
        later = sorted(d for d in ser if d > day)[:3]
        earlier = sorted((d for d in ser if d < day), reverse=True)[:3]
        for ref in later + earlier:            # nearest day both sources have
            ref_row = (bhav_for(ref) or {}).get(s)
            if ref_row:
                fills.setdefault(s, {})[day] = [row["close"], row["high"], row["low"],
                                                ref, ref_row["close"]]
                n += 1
                break
    return n


def apply_official_bars(cache, highs, lows, fills):
    """Write every recorded official bar into the caches, scaled by Yahoo's
    close / the official close on its reference day — so a split or bonus
    after the fill is followed too.  Returns how many bars were written."""
    n = 0
    for s, days in fills.items():
        ser = cache.get(s)
        if not ser:
            continue
        for day, (c, h, lw, ref, ref_c) in days.items():
            if ref not in ser or not ref_c:
                continue
            k = ser[ref] / ref_c
            ser[day] = round(c * k, 4)
            highs.setdefault(s, {})[day] = round(h * k, 4)
            lows.setdefault(s, {})[day] = round(lw * k, 4)
            n += 1
    return n


BAD_BAR_TOL = 0.005       # Yahoo close vs NSE close beyond this = a wrong bar
BAD_BAR_AGREE = 0.002     # ...when both neighbouring sessions agree within this


def _agrees(ser, bhav, sym, day):
    row = (bhav or {}).get(sym)
    return bool(row and row["close"] and day in ser
                and abs(ser[day] / row["close"] - 1) <= BAD_BAR_AGREE)


def find_bad_bars(cache, have, fills, bhav_for, sessions):
    """Single wrong Yahoo closes on thin stocks (SAPPL 20-Nov-2026: 318.40,
    a copy of the day before, vs NSE's 330.00).  A bar is wrong when it
    differs from the bhavcopy while the sessions on either side agree — an
    isolated miss, not a split/dividend adjustment (that shifts every earlier
    bar alike).  Checks the last `sessions` sessions; → {day: [syms]}."""
    recent = sorted(cache.get("__BENCH__", {}))[-(sessions + 1):]
    bad = {}
    for i in range(1, len(recent)):
        day, prev = recent[i], recent[i - 1]
        nxt = recent[i + 1] if i + 1 < len(recent) else None
        bhav = bhav_for(day)
        if not bhav:
            continue
        for s in have:
            ser, row = cache[s], bhav.get(s)
            if (not row or not row["close"] or day not in ser
                    or day in fills.get(s, {})
                    or abs(ser[day] / row["close"] - 1) <= BAD_BAR_TOL):
                continue
            if _agrees(ser, bhav_for(prev), s, prev) and (
                    nxt is None or _agrees(ser, bhav_for(nxt), s, nxt)):
                bad.setdefault(day, []).append(s)
    return bad


def fill_stock_gaps(cache, highs, lows, have, today=None, extra_days=(),
                    recheck=5):
    """Per-stock gaps: Yahoo sometimes serves a null daily bar for single
    symbols (fresh listings, renamed tickers) or a stale one (purged outage
    days such as 2025-03-18) on days the market traded.  For the last WINDOW
    past sessions plus `extra_days`, holes (traded before AND after, or the
    latest session) are recorded from the NSE bhavcopy (Indian IPs only),
    then every recorded bar is (re)applied, scaled to Yahoo's adjusted
    series.  Returns {date: n_newly_recorded}."""
    if today is None:
        today = dt.datetime.now(IST).date().isoformat()
    fills = load_json_cache(OFFICIAL_FILLS)
    days = [d for d in sorted(cache.get("__BENCH__", {})) if d < today][-WINDOW:]
    days = sorted(set(days) | {d for d in extra_days if d < today})
    bhav_for = bhavcopy_memo()
    recorded = {}
    for day in days:
        # suspended stocks have no later bars → no download every run
        gaps = [s for s in have
                if day not in cache[s] and day not in fills.get(s, {})
                and min(cache[s]) < day
                and (max(cache[s]) > day or day == days[-1])]
        if gaps:
            n = record_official_bars(cache, day, gaps, fills, bhav_for)
            if n:
                recorded[day] = n
    fixed = {}
    for day, syms in find_bad_bars(cache, have, fills, bhav_for, recheck).items():
        n = record_official_bars(cache, day, syms, fills, bhav_for)
        if n:
            fixed[day] = syms
    if fixed:
        print("Replaced wrong Yahoo closes with NSE's: "
              + ", ".join(f"{d} {', '.join(s[:6])}{' …' if len(s) > 6 else ''}"
                          for d, s in sorted(fixed.items())))
    if fills and (recorded or fixed):
        apply_official_bars(cache, highs, lows, fills)
        write_json_atomic(OFFICIAL_FILLS, fills)
        write_json_atomic(PRICE_CACHE, cache)
        write_json_atomic(HIGH_CACHE, highs)
        write_json_atomic(LOW_CACHE, lows)
    elif fills:
        if apply_official_bars(cache, highs, lows, fills):
            write_json_atomic(PRICE_CACHE, cache)
            write_json_atomic(HIGH_CACHE, highs)
            write_json_atomic(LOW_CACHE, lows)
    if recorded:
        print("Filled per-stock Yahoo gaps from NSE bhavcopy: "
              + ", ".join(f"{d} ({n})" for d, n in recorded.items()))
    return recorded


# --------------------------------------------------------------------------- #
#  Investing.com fallback scraper (parses the page's embedded JSON)
# --------------------------------------------------------------------------- #
_INV_URL = "https://www.investing.com/indices/s-p-cnx-500-historical-data"
_INV_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "en-US,en;q=0.9",
}


def _scrape_investing_com():
    """Scrape recent NIFTY 500 closes from Investing.com.  Returns {date: close}
    for the last ~20 trading days, or None on any failure (network, block, parse).
    The page embeds the historical table as a JSON blob
    ("historicalData":{"data":[{...,"rowDateTimestamp":"2026-07-29T00:00:00Z",
    "last_closeRaw":"23352.59...",...}]}) — we bracket-match and json.loads it,
    which is far more robust than regexing the rendered table HTML."""
    try:
        r = _session().get(_INV_URL, headers=_INV_HEADERS, timeout=20)
        if r.status_code != 200:
            return None
        html = r.text
    except Exception:
        return None

    i = html.find('"historicalData":{"data":[')
    if i < 0:
        return None
    start = html.find("[", i)
    if start < 0:
        return None
    # Bracket-match to find the end of the JSON array (string-aware).
    depth, j, in_str, esc = 0, start, False, False
    while j < len(html):
        ch = html[j]
        if esc:
            esc = False
        elif ch == "\\":
            esc = True
        elif ch == '"':
            in_str = not in_str
        elif not in_str:
            if ch in "[{":
                depth += 1
            elif ch in "]}":
                depth -= 1
                if depth == 0:
                    break
        j += 1
    if j >= len(html):
        return None
    try:
        data = json.loads(html[start:j + 1])
    except Exception:
        return None

    out = {}
    for row in data:
        try:
            out[row["rowDateTimestamp"][:10]] = float(row["last_closeRaw"])
        except (KeyError, TypeError, ValueError):
            continue
    return out if out else None


def fake_flat_days(cache, have, sample=300):
    """Dates whose stock bars are >90% flat duplicates of each stock's
    PREVIOUS bar (sorted by date): Yahoo's holiday artifacts and stale-carry
    outage days (2025-03-18).  One pass over a sample of symbols.  Real
    trading days virtually never have >90% flat closes."""
    flat, total = Counter(), Counter()
    for s in have[:sample]:
        ser = cache.get(s) or {}
        ds = sorted(ser)
        for a, b in zip(ds, ds[1:]):
            total[b] += 1
            if ser[b] == ser[a]:
                flat[b] += 1
    return {d for d, n in total.items() if n >= 100 and flat[d] / n > 0.9}


def is_fake_flat_day(cache, have, day, sample=300):
    """True when `day` looks fake (see fake_flat_days) — such dates must never
    be filled into the benchmark."""
    return day in fake_flat_days(cache, have, sample)


def fill_benchmark_gaps(bench, cache, have, thresh, inv=None):
    """Fill benchmark days that Yahoo missed (index symbols occasionally publish
    null OHLC while individual stocks publish fine).  Fallback chain per missing
    date: (1) Investing.com scrape (`inv`; fetched here when not supplied) →
    (2) synthetic: previous benchmark close × (1 + equal-weight mean stock return),
    requiring ≥ 100 stocks.  Only dates with broad stock coverage (≥ `thresh`)
    are considered.  Mutates `bench`; returns [(date, method), ...] filled."""
    bench_dates = set(bench.keys())
    all_dates = set()
    for s in have:
        all_dates.update(cache[s].keys())
    # Historical gaps are legitimate too (e.g. 2025-01-01 / 2026-01-01: NSE
    # traded but Yahoo's index bar is simply absent).  Fake holiday-bar days
    # are already excluded via is_holiday / is_fake_flat_day below, so no
    # date-window cutoff is needed.
    missing = sorted(d for d in all_dates if d not in bench_dates
                     if sum(1 for s in have if d in cache[s]) >= thresh
                     if not is_holiday(d)
                     if not is_fake_flat_day(cache, have, d))
    if not missing:
        return []
    if inv is None:
        inv = _scrape_investing_com()
    filled = []
    for d in missing:
        val, method = None, None
        # (1) Investing.com — real index close, always preferred
        if inv and d in inv:
            val, method = inv[d], "investing.com"
        # (2) Synthetic from equal-weight stock returns (last resort)
        if val is None:
            prev_dates = sorted(dd for dd in bench_dates if dd < d)
            if prev_dates:
                prev_d = prev_dates[-1]
                returns = []
                for s in have:
                    if prev_d in cache[s] and d in cache[s]:
                        p0, p1 = cache[s][prev_d], cache[s][d]
                        if p0 and p0 > 0:
                            returns.append(p1 / p0 - 1)
                if len(returns) >= 100:
                    val = round(bench[prev_d] * (1 + sum(returns) / len(returns)), 2)
                    method = "synthetic"
        if val is not None:
            bench[d] = val
            filled.append((d, method))
    return filled




# --------------------------------------------------------------------------- #
#  JSON export for the FastAPI backend
# --------------------------------------------------------------------------- #
def save_rs_json(levels, breadth, meta, path, rotation=None, flows=None, post=None):
    """Write precomputed RS data so the backend can serve it without recomputing.
    `post(data)` may add derived sections (decisions, track record) first."""
    data = {
        "meta": meta,
        "breadth": breadth if breadth else {"dates": [], "osc": [], "n": 0},
        "rotation": rotation or {"dates": [], "groups": []},
        "flows": flows or {},
        "levels": [],
    }
    gid = 0
    for key, label, items in levels:
        level_data = {"key": key, "label": label, "groups": []}
        for it in items:
            members_out = []
            for m in it["members"]:
                members_out.append({
                    "n": m["name"], "s": m["sym"],
                    "r": [round(x, 3) for x in m["rs"]],
                    "p": round(m["pct"], 4),
                    "e": m.get("ema") or [-1] * len(EMA_PERIODS),
                    "b": m.get("rse", -1),
                    "d": m.get("d"),
                    "l": round(m["ltp"], 2) if m.get("ltp") is not None else None,
                    "h": round(m["hi52"], 1) if m.get("hi52") is not None else None,
                    "a": round(m["adr"], 2) if m.get("adr") is not None else None,
                    "nw": m.get("new"),       # new listing: days since listing
                    "m1": round(m["m1"], 2) if m.get("m1") is not None else None,
                    "m3": round(m["m3"], 2) if m.get("m3") is not None else None,
                    "d1": round(m["d1"], 2) if m.get("d1") is not None else None,
                    "w1": round(m["w1"], 2) if m.get("w1") is not None else None,
                    "cap": m.get("cap"),      # Large / Mid / Small / Micro / New
                    "tv": round(m["tv"], 2) if m.get("tv") is not None else None,
                    "rr": m.get("rr"),        # RS rating 1-99 (vs all stocks)
                    "vr": m.get("vr"),        # volume ÷ 50-day average
                    "vd": m.get("vd"),        # 10-day ÷ prior 50-day volume (dry-up)
                    "tt": m.get("tt"),        # 10-day range % (tightness)
                    "dl": m.get("dl"),        # delivery % today (EQ series)
                    "dla": m.get("dla"),      # delivery %, 20-session average
                })
                if m.get("ev"):               # upcoming event: "YYYY-MM-DD Results"
                    members_out[-1]["ev"] = m["ev"]
                if m.get("ipo"):              # mainboard IPO in the last year
                    members_out[-1]["ipo"] = m["ipo"]
                if m.get("wk"):               # weekly 10-SMA trend {s, d, u, n}
                    members_out[-1]["wk"] = m["wk"]
                if m.get("htf"):              # High Tight Flag setup (maths.htf_state)
                    members_out[-1]["htf"] = m["htf"]
                if m.get("htr"):              # forming / near-miss HTF (maths.htf_radar)
                    members_out[-1]["htr"] = m["htr"]
                for k in ("fbd", "fbw"):        # flat-top base, daily / weekly (maths.flat_base)
                    if m.get(k):
                        members_out[-1][k] = m[k]
            level_data["groups"].append({
                "id": gid, "name": it["name"],
                "n": it["n"], "pct": round(it["pct"], 4),
                "dp": it.get("dp"),
                "r": [round(x, 3) for x in it["rs"]],
                "members": members_out,
            })
            gid += 1
        data["levels"].append(level_data)
    if post:
        post(data)
    write_json_atomic(path, data)


# --------------------------------------------------------------------------- #
#  Main
# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="only use first N stocks (test)")
    ap.add_argument("--html-only", action="store_true", help="rebuild outputs from cached prices only (no fetching)")
    ap.add_argument("--refresh", action="store_true",
                    help="(default behaviour now; kept for compatibility)")
    ap.add_argument("--recheck", type=int, default=5, metavar="N",
                    help="compare the last N sessions with NSE's bhavcopy and "
                         "replace wrong single Yahoo bars (default 5)")
    ap.add_argument("--fast", action="store_true",
                    help="incremental top-up only — quicker, but leaves historical "
                         "data un-revalidated and drifts the breadth oscillator")
    args = ap.parse_args()

    # One build at a time: run_daily.sh in a terminal + the website's Update
    # Prices button both write the caches — concurrent runs interleave JSON
    # writes and corrupt them. flock is released automatically on exit.
    try:
        import fcntl
        _lock_fh = open(BUILD_LOCK, "w")
        fcntl.flock(_lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("Another build is already running (website button / terminal?). "
                 "Wait for it to finish and retry.")
    except ImportError:
        pass   # non-POSIX platform — skip the lock

    universe = read_universe()
    if args.limit:
        universe = universe[:args.limit]
    print(f"Universe: {len(universe)} stocks, "
          f"{len({u['sector'] for u in universe if u['sector']})} sectors, "
          f"{len({u['industry'] for u in universe if u['industry']})} industries, "
          f"{len({u['basic'] for u in universe if u['basic']})} basic industries.")

    # ---- price cache (keyed by NSE symbol; benchmark under '__BENCH__') ----
    cache = load_json_cache(PRICE_CACHE)
    highs = load_json_cache(HIGH_CACHE)
    lows = load_json_cache(LOW_CACHE)
    volumes = load_json_cache(VOLUME_CACHE)
    changes = read_symbol_changes()

    if not args.html_only:
        if args.fast:
            n_new = sum(1 for u in universe
                        if len(cache.get(u["sym"], {})) < MIN_BARS
                        or len(highs.get(u["sym"], {})) < MIN_BARS
                        or len(lows.get(u["sym"], {})) < MIN_BARS)
            print(f"Fetching from Yahoo ({BENCHMARK_NAME}=^CRSLDX + {len(universe)} "
                  f"stocks): {n_new} full-history, {len(universe)-n_new} top-up "
                  f"(--fast: history not re-validated) ...")
        else:
            print(f"Fetching from Yahoo ({BENCHMARK_NAME}=^CRSLDX + {len(universe)} "
                  f"stocks): full {FULL_RANGE} history for all (re-validates history) ...")
        # renamed symbols: also pull the old ticker for its pre-rename history
        olds = [{"sym": o} for o, _n in changes if not cache.get(o)]
        ok, miss = fetch_prices(universe + olds, cache, highs, lows, args.fast, volumes)
        print(f"Fetched/cached {ok} series; {len(miss)} failures.")
        if miss[:10]:
            print("  sample failures:", miss[:10])

    if stitch_renamed((cache, highs, lows), changes):
        # persist, so the backend's per-stock charts see the full history too
        for path, obj in ((PRICE_CACHE, cache), (HIGH_CACHE, highs), (LOW_CACHE, lows)):
            write_json_atomic(path, obj)

    bench = cache.get("__BENCH__", {})
    if not bench:
        sys.exit("No benchmark data in cache. Run a full fetch (drop --html-only).")

    have = [u["sym"] for u in universe if cache.get(u["sym"])]
    thresh = max(1, int(0.5 * len(have)))

    # Repair null daily bars from intraday (Yahoo gap pattern) — fetch-based
    # runs only; --html-only must stay offline.  Provenance records which
    # dates came from something other than Yahoo's daily bars.
    prov = load_json_cache(PROVENANCE)
    if not args.html_only:
        _rep = repair_intraday_gap(cache, highs, lows, have, thresh, prov=prov)
        purged = purge_flat_carries(cache, highs, lows, have)
        fill_stock_gaps(cache, highs, lows, have, extra_days=purged,
                        recheck=args.recheck)

    # NSE's official daily file: fixes Yahoo's partial split adjustments,
    # fills history Yahoo lacks, and carries delivery % (rs_engine/nse_archive)
    arc = load_json_cache(nse_archive.ARCHIVE)
    if not args.html_only:
        try:
            got = nse_archive.update(arc, sorted(bench)[-nse_archive.KEEP_SESSIONS:], _session())
            if got:
                write_json_atomic(nse_archive.ARCHIVE, arc)
                print(f"NSE daily archive: {len(got)} new session(s)")
        except Exception as e:
            print("NSE daily archive update failed:", e)
    rb = nse_archive.rebase(cache, highs, lows, arc, have, volumes, sessions=bench)
    if rb["changed"] or rb["added"]:
        if rb["changed"]:
            worst = sorted(rb["changed"].items(), key=lambda kv: -kv[1])[:5]
            print(f"Rebased on NSE's official prices: {len(rb['changed'])} stock(s) corrected "
                  f"(largest: " + ", ".join(f"{s} {v}%" for s, v in worst) + ")")
        if rb["added"]:
            print(f"Sessions from NSE that Yahoo lacks: {len(rb['added'])} stock(s), "
                  f"{sum(rb['added'].values())} sessions")
        for path, obj in ((PRICE_CACHE, cache), (HIGH_CACHE, highs), (LOW_CACHE, lows),
                          (VOLUME_CACHE, volumes)):
            write_json_atomic(path, obj)
    # Always persist the sidecar (empty = every bar came from Yahoo) so audit
    # checks and fresh runners see the file.
    write_json_atomic(PROVENANCE, prov)

    # Reference window = last WINDOW benchmark dates that ALSO have broad stock
    # coverage, so a benchmark day that leads the stock cache can't null out RS.
    bench_dates = sorted(bench.keys())

    # Fill benchmark gaps.  Yahoo occasionally misses a day for index symbols
    # (^CRSLDX, ^NSEI, etc.) while publishing individual stocks.
    # Fallback chain: (1) Investing.com scrape → (2) synthetic from stock returns.
    _filled = fill_benchmark_gaps(bench, cache, have, thresh)
    if _filled:
        print(f"Filled {len(_filled)} missing benchmark date(s): "
              + ", ".join(f"{d} via {m}" for d, m in _filled))
        # Persist so fills survive future --html-only runs
        write_json_atomic(PRICE_CACHE, cache)
        for d, m in _filled:
            prov[d] = m
        write_json_atomic(PROVENANCE, prov)
    off = purge_off_session(cache, highs, lows, volumes, have, set(bench))
    if off:
        print(f"Dropped {sum(off.values())} bar(s) on non-session days (holiday "
              f"carry-forwards / special sessions) from {len(off)} stock(s)")
        for path, obj in ((PRICE_CACHE, cache), (HIGH_CACHE, highs), (LOW_CACHE, lows),
                          (VOLUME_CACHE, volumes)):
            write_json_atomic(path, obj)
    covered = [d for d in bench_dates
               if sum(1 for s in have if d in cache[s]) >= thresh]
    ref_dates = (covered or bench_dates)[-WINDOW:]
    if len(ref_dates) < WINDOW:
        print(f"Warning: only {len(ref_dates)} usable days with broad coverage.")
    if ref_dates and bench_dates[-1] != ref_dates[-1]:
        print(f"Note: window ends {ref_dates[-1]} — benchmark has data through "
              f"{bench_dates[-1]} but stocks don't yet; run with --refresh.")

    # Breadth oscillator uses ALL stock dates (not just benchmark dates), since
    # it only needs advancers/decliners.  Yahoo can occasionally miss a day for
    # the benchmark index (e.g. ^CRSLDX) while still publishing individual stocks.
    _all_stock_dates = set()
    for s in have:
        _all_stock_dates.update(cache[s].keys())
    breadth_dates = sorted(d for d in _all_stock_dates
                           if sum(1 for s in have if d in cache[s]) >= thresh)

    # ---- group members and compute RS for one classification level ----
    skipped_breaks = []
    stock_cache = {}       # sym -> metrics (shared by all four levels)
    caps = read_cap_classes()
    upcoming = next_events(read_events(), ref_dates[-1])
    # market-session calendar up to the window end: returns and the 52-week
    # high count sessions, not a stock's own bars (illiquid stocks skip days)
    cal = [d for d in sorted(bench) if d <= ref_dates[-1]]
    year_start = cal[-252] if len(cal) >= 252 else cal[0]
    # thinly traded stocks (skip sessions, < ₹1 cr/day) are left out of every
    # ranking: their untraded days carry the last price, so RS isn't real
    illiquid = sorted(u["sym"] for u in universe if cache.get(u["sym"])
                      and is_illiquid(cache[u["sym"]], volumes.get(u["sym"]), ref_dates))
    illiq = set(illiquid)
    if illiquid:
        print(f"Left out of the rankings: {len(illiquid)} thinly traded stock(s) "
              f"(skipped a session in the window, < ₹1 cr/day): {illiquid[:12]}"
              f"{' …' if len(illiquid) > 12 else ''}")
    ratings = rs_ratings({u["sym"]: cache[u["sym"]] for u in universe
                          if cache.get(u["sym"]) and u["sym"] not in illiq}, ref_dates[-1])
    ipo_list = read_ipos()

    def stock_metrics(u, ser):
        """Full-window metrics, or — for a stock listed INSIDE the window with
        every session since — the same metrics over its days since listing,
        tagged "new" (= that day count).  None otherwise (gaps, < 2 days)."""
        sym = u["sym"]
        if sym not in stock_cache:
            dates, new = ref_dates, None
            first = min(ser)
            if first > ref_dates[0]:                     # listed inside the window
                dates = [d for d in ref_dates if d >= first]
                new = len(dates)
                if new < 2 or any(d not in ser for d in dates):
                    dates = None
            srs = equal_weight_rs([ser], bench, dates)[0] if dates else None
            st = None
            if srs is not None:
                brk = last_break_date(ser, 252)   # restart metrics after a demerger
                post = {d: v for d, v in ser.items() if d >= brk} if brk else ser
                ef, price = ema_flags(post)
                st = {"name": u["name"], "sym": sym,
                      "rs": srs, "pct": percentrank_inc(srs, srs[-1]),
                      "ema": ef, "ltp": price,
                      "rse": rs_ema_flag(post, bench),
                      "hi52": pct_off_high(highs.get(sym, {}), price,
                                           since=max(brk or "", year_start)),
                      "adr": adr_pct(highs.get(sym, {}), lows.get(sym, {}), since=brk),
                      "new": new,
                      "m1": period_return(ser, 20, cal), "m3": period_return(ser, 63, cal),
                      "d1": period_return(ser, 1, cal), "w1": period_return(ser, 5, cal),
                      "tv": avg_turnover_cr(ser, volumes.get(sym, {}), 20),
                      "rr": ratings.get(sym),
                      "cap": cap_class(sym, caps, len(ser)),
                      "ev": upcoming.get(sym),
                      "ipo": ipo_metrics(ser, ipo_list.get(sym), cal, bench,
                                         raw_first=nse_archive.raw_close(arc, sym, min(ser))),
                      "wk": weekly_trend(weekly_closes(ser, since=brk)),
                      "htf": htf_from_series(ser, highs.get(sym, {}), lows.get(sym, {}),
                                             volumes.get(sym, {}), since=brk,
                                             vsince=listing_vsince(ser, min(bench))),
                      "htr": htf_radar_from_series(ser, highs.get(sym, {}), lows.get(sym, {}),
                                                   volumes.get(sym, {}), since=brk,
                                                   vsince=listing_vsince(ser, min(bench))),
                      "fbd": flat_base_from_series(ser, highs.get(sym, {}), lows.get(sym, {}),
                                                   volumes.get(sym, {}), since=brk),
                      "fbw": flat_base_from_series(ser, highs.get(sym, {}), lows.get(sym, {}),
                                                   volumes.get(sym, {}), since=brk, weekly=True),
                      **setup_metrics(ser, highs.get(sym, {}), lows.get(sym, {}),
                                      volumes.get(sym, {}), since=brk,
                                      vsince=listing_vsince(ser, min(bench))),
                      **nse_archive.delivery_metrics(arc.get(sym), ref_dates[-1])}
            stock_cache[sym] = st
        st = stock_cache[sym]
        return dict(st) if st else None    # copy: deltas are set per member row

    def compute(level):
        groups = defaultdict(list)
        for u in universe:
            g = u[level]
            if g:
                groups[g].append(u)
        out = []
        for gname, members in groups.items():
            series, stocks = [], []
            for u in members:
                ser = cache.get(u["sym"])
                if not ser or u["sym"] in illiq:
                    continue
                # a corporate action inside the RS window would swamp the equal-weight
                # group index (a "+2000% day" is a demerger, not performance) — leave
                # such a stock out of the aggregate entirely.
                if last_break_date({d: ser[d] for d in ref_dates if d in ser},
                                   len(ref_dates)):
                    skipped_breaks.append(u["sym"])
                    continue
                st = stock_metrics(u, ser)
                if st is None:
                    continue
                stocks.append(st)
                # only stocks with a full window enter the group index — one
                # with gaps (or a fresh listing) would make the equal-weight
                # average jump as the constituent set changes; new listings
                # are listed in the group, ranked since their listing day
                if not st["new"]:
                    series.append(ser)
            if not series:
                continue
            rs, n = equal_weight_rs(series, bench, ref_dates)
            if rs is None:
                continue
            stocks.sort(key=lambda x: x["pct"], reverse=True)   # new listings by RS% too
            out.append({"name": gname, "n": n, "rs": rs,
                        "pct": percentrank_inc(rs, rs[-1]), "members": stocks})
        out.sort(key=lambda x: x["pct"], reverse=True)
        return out

    levels = [(key, label, compute(key)) for key, label in LEVELS]
    print("Computed RS for " +
          ", ".join(f"{len(items)} {label.lower()}" for _, label, items in levels) + ".")
    if skipped_breaks:
        uniq = sorted(set(skipped_breaks))
        print(f"Excluded {len(uniq)} stock(s) from the group index — corporate action "
              f"inside the {WINDOW}-day RS window: {uniq[:12]}")

    # market-breadth oscillator over the full cached history
    breadth = None
    try:
        bdates, bosc, bn = compute_breadth(universe, cache, breadth_dates)
        macros = compute_macro_breadth(universe, cache, breadth_dates)
        breadth = {"dates": bdates, "osc": bosc, "n": bn, "macros": macros,
                   "divergence": detect_breadth_divergence(
                       cache.get("__BENCH__", {}), bdates, bosc),
                   "market": index_trend(cache.get("__BENCH__", {}))}
        if bosc:
            print(f"Breadth oscillator: {len(bosc)} days "
                  f"({bdates[0]} → {bdates[-1]}), latest {bosc[-1]:+.1f} "
                  f"({len(macros)} macro charts)")
        else:
            print("Breadth oscillator: not enough history (run --refresh for more).")
    except Exception as e:
        print("breadth calc failed:", e)

    n_stocks = sum(1 for u in universe if cache.get(u["sym"]))
    level_members = set()
    for _key, _label, items in levels:
        for it in items:
            for m in it["members"]:
                if not m["new"]:              # new listings stay on the IPO watch
                    level_members.add(m["sym"])
    n_window = len(level_members)
    excluded = sorted(u["sym"] for u in universe
                      if cache.get(u["sym"]) and u["sym"] not in level_members)
    if excluded:
        print(f"Window coverage: {n_window}/{n_stocks} stocks. "
              f"{len(excluded)} not in the view (no full window data today): "
              f"{excluded[:12]}{' …' if len(excluded) > 12 else ''}")

    # ---- Phase 4: ranking archive + daily deltas vs the previous snapshot ----
    seed_from_rs_data(RS_DATA_JSON)        # archive behind the published file?
    window_end = ref_dates[-1] if ref_dates else ""
    # deltas vs the last EARLIER window — a same-day rebuild must compare with
    # yesterday again, not with today's own archived line
    prev_snap = load_previous_snapshot(before=window_end)
    append_snapshot(levels, window_end)
    if prev_snap:
        pg = prev_snap.get("g", {})
        pm = prev_snap.get("m", {})
        for key, _l, items in levels:
            for it in items:
                p = pg.get(key, {}).get(it["name"])
                it["dp"] = round((it["pct"] - p) * 100, 1) if p is not None else None
                for stock in it["members"]:
                    q = pm.get(stock["sym"])
                    stock["d"] = (round((stock["pct"] - q) * 100, 1)
                                  if q is not None else None)

    ipo = build_ipo_watch(universe, cache, set(excluded),
                          cache.get("__BENCH__", {}))
    rotation = compute_rotation([u for u in universe if u["sym"] not in illiq],
                                cache, cache.get("__BENCH__", {}),
                                breadth_dates) if breadth_dates else \
        {"dates": [], "groups": []}
    if ipo:
        print(f"IPO watch: {len(ipo)} new listing(s) awaiting their first "
              f"{WINDOW}-day ranking: {[i['s'] for i in ipo[:8]]}")

    with open(MASTER_CSV, "rb") as fh:
        master_sha = hashlib.sha256(fh.read()).hexdigest()
    meta = {
        "drange": f"{ref_dates[0]} → {ref_dates[-1]}" if ref_dates else "n/a",
        "window_dates": ref_dates,
        "gen": dt.datetime.now(IST).strftime("%Y-%m-%d %H:%M"),   # IST on CI too
        "master_sha": master_sha,
        "n_stocks": n_stocks,
        "n_window": n_window,
        "excluded": excluded,
        "illiquid": illiquid,
        "src": prov,
        "ipo": ipo,
    }
    def add_decisions(data):
        """Focus / Swing picks (one set of rules for the pages, the pick log
        and the evening brief) and their track record."""
        try:
            dec = decide_from_rs_data(data)
            data["decide"] = dec
            if not args.limit:
                track.save_pick(track.pick_record(dec))
            uni = [{"sym": u["sym"], "sector": u["sector"],
                    "cap": cap_class(u["sym"], caps, len(cache.get(u["sym"], {})))}
                   for u in universe if u["sym"] not in illiq]
            data["track"] = track.track_for_site(track.evaluate(track.read_picks(), cache, uni))
        except Exception as e:                      # never lose the build over it
            print("decisions / track record failed:", e)

    save_rs_json(levels, breadth, meta, RS_DATA_JSON, rotation, build_flows(),
                 post=add_decisions)
    print(f"Wrote {RS_DATA_JSON}")
    write_daily_report(data_path("daily_report.html"),
                       meta, breadth, levels, ipo)
    print(f"Wrote {data_path('daily_report.html')}")


if __name__ == "__main__":
    main()
