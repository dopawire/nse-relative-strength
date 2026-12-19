"""Paper trader rules (rs_engine.autotrade) on hand-made bars."""
import json

import pytest

from rs_engine import autotrade as at


@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    import backend.main as m
    with TestClient(m.app, headers={"X-NSE-RS": "1"}) as c:
        yield c

S = at.settings_with_defaults({"slippage_pct": 0, "risk_pct": 0.75, "stop_adr": 1.0,
                                "max_position_pct": 20, "partial": 0.5,
                                "regime_mult": {"mixed": 0.5}})


def flat_bars(n=30, c=100.0, h=101.0, lo=99.0, start=1):
    return [(f"2026-10-{d:02d}", c, h, lo) for d in range(start, start + n)][-n:]


def member(**kw):
    m = {"s": "ABC", "n": "Abc Ltd", "a": 3.0, "rr": 90, "h": 2.0, "tt": 4.0, "vd": 0.7,
         "industry": "Hot", "sector": "X"}
    m.update(kw)
    return m


def test_breakout_levels_cap_the_stop_at_one_adr():
    bars = flat_bars(10, c=100, h=102, lo=90)            # range low 10% under: too wide
    trig, stop, limit, _ = at.levels("breakout", member(), bars, S)
    assert trig > 102 and trig == at.tick_up(trig)
    assert stop == at.tick_down(trig * (1 - 0.03))      # 1 ADR under the trigger
    assert limit > trig


def test_breakout_levels_use_the_range_low_when_tighter():
    bars = flat_bars(10, c=100, h=101, lo=99.5)
    trig, stop, _, _ = at.levels("breakout", member(), bars, S)
    assert stop == at.tick_down(99.5 - at.TICK)


def test_trigger_too_far_is_skipped():
    bars = flat_bars(9, c=100, h=101, lo=99) + [("2026-10-20", 92.0, 101.0, 91.0)]
    assert at.levels("breakout", member(), bars, S) is None     # 10% above the close, ADR 3%


def test_htf_broken_out_is_skipped_and_early_trigger_used():
    bars = flat_bars(20, c=100, h=101, lo=99)
    assert at.levels("htf", member(htf={"bo": 2, "p": 120}), bars, S) is None
    trig, stop, _, note = at.levels("htf", member(htf={"bo": None, "p": 115, "et": 102, "es": 94, "eb": None}), bars, S)
    assert 102 < trig < 103 and stop < 94 and "early" in note


def test_size_follows_risk_regime_and_cap():
    row = {"trig": 100.0, "stop": 95.0, "limit": 101.0}
    assert at.size(row, 500000, "on", S) == (750, 3750.0)       # 0.75% of 5L ÷ ₹5
    assert at.size(row, 500000, "mixed", S)[0] == 375
    assert at.size(row, 500000, "off", S) == (0, 0.0)
    tight = {"trig": 100.0, "stop": 99.9, "limit": 101.0}       # 20% of equity caps it
    assert at.size(tight, 500000, "on", S)[0] == int(100000 // 101.0)


def test_results_within():
    assert at.results_within("2026-12-02 Results", "2026-11-27", 14)
    assert not at.results_within("2026-12-02 Fund raising", "2026-11-27", 14)
    assert not at.results_within("2027-01-30 Results", "2026-11-27", 14)


def ledger_with_order(**o):
    L = at.new_ledger(S)
    L["asof"] = "2026-11-02"
    L["orders"] = [{"sym": "ABC", "n": "Abc", "kind": "breakout", "trig": 100.0, "stop": 95.0,
                    "limit": 101.0, "qty": 100, **o}]
    return L


def run_day(L, day, bars, ema=None, ev=None):
    at.step(L, day, lambda s: bars.get(s), lambda s: ema, lambda s: ev, S)


def test_fill_at_trigger_then_partial_breakeven_and_trail():
    L = ledger_with_order()
    run_day(L, "2026-11-03", {"ABC": (100.5, 101.0, 99.0)})
    p = L["positions"][0]
    assert p["entry"] == 100.0 and p["qty"] == 100 and L["cash"] == 500000 - 10000
    run_day(L, "2026-11-04", {"ABC": (109.0, 111.0, 104.0)}, ema=100)    # 2R = 110
    p = L["positions"][0]
    assert p["partial"] and p["qty"] == 50 and p["stop"] == 100.0
    run_day(L, "2026-11-05", {"ABC": (104.0, 106.0, 103.0)}, ema=105)    # close under the EMA
    assert not L["positions"]
    t = L["trades"][0]
    assert t["pnl"] == 50 * 10 + 50 * 4 and t["r"] == round(700 / 500, 2)


def test_keep_all_arms_breakeven_and_trails():
    K = {**S, "partial": 0}
    L = ledger_with_order()
    at.step(L, "2026-11-03", lambda s: (100.5, 101.0, 99.0), lambda s: None, lambda s: None, K)
    at.step(L, "2026-11-04", lambda s: (109.0, 111.0, 104.0), lambda s: 100, lambda s: None, K)
    p = L["positions"][0]
    assert p["partial"] and p["qty"] == 100 and p["stop"] == 100.0 and not L["trades"]
    at.step(L, "2026-11-05", lambda s: (120.0, 121.0, 110.0), lambda s: 112, lambda s: None, K)
    assert L["positions"]                                           # above the EMA: hold
    at.step(L, "2026-11-06", lambda s: (111.0, 119.0, 110.5), lambda s: 113, lambda s: None, K)
    assert not L["positions"] and L["trades"][0]["pnl"] == 1100 and L["trades"][0]["r"] == 2.2


def test_gap_above_limit_is_not_chased_and_gap_within_limit_fills_at_limit():
    L = ledger_with_order()
    run_day(L, "2026-11-03", {"ABC": (104.0, 105.0, 102.0)})
    assert not L["positions"] and L["events"][0]["t"] == "skip"
    L = ledger_with_order()
    run_day(L, "2026-11-03", {"ABC": (100.8, 101.5, 100.5)})
    assert L["positions"][0]["entry"] == 101.0


def test_same_day_stop_and_gap_down_stop():
    L = ledger_with_order()
    run_day(L, "2026-11-03", {"ABC": (96.0, 100.5, 94.0)})
    assert not L["positions"] and L["trades"][0]["reason"] == "stop (same day)"
    L = ledger_with_order()
    run_day(L, "2026-11-03", {"ABC": (100.5, 101.0, 99.0)})
    run_day(L, "2026-11-04", {"ABC": (90.0, 92.0, 88.0)})               # whole day under the stop
    assert L["trades"][0]["exit"] == 90.0 and L["trades"][0]["r"] == -2.0


def test_unfilled_orders_expire_and_time_stop():
    L = ledger_with_order()
    run_day(L, "2026-11-03", {"ABC": (98.0, 99.0, 97.0)})
    assert not L["orders"] and not L["positions"]
    L = ledger_with_order()
    run_day(L, "2026-11-03", {"ABC": (100.5, 101.0, 99.0)})
    for d in range(4, 4 + S["max_days"]):
        run_day(L, f"2026-11-{d:02d}", {"ABC": (101.0, 102.0, 100.0)}, ema=99)
    assert not L["positions"] and L["trades"][0]["reason"].startswith("time stop")


def test_plan_skips_held_and_risk_off():
    bars = flat_bars(30, c=100, h=101, lo=99.5)
    dec = {"asof": "2026-10-30", "regime": {"level": "on"}, "hot": ["Hot"],
           "breakouts": ["ABC", "DEF"], "pullbacks": [], "ipos": [], "weekly": [], "htf": []}
    members = {"ABC": member(), "DEF": member(s="DEF", n="Def")}
    L = at.new_ledger(S)
    orders = at.plan(L, dec, members, lambda s: bars, S)
    assert [o["sym"] for o in orders] == ["ABC", "DEF"] and all(o["qty"] > 0 for o in orders)
    L["positions"] = [{"sym": "ABC", "entry": 100, "qty": 1, "stop": 95, "last": 100}]
    assert [o["sym"] for o in at.plan(L, dec, members, lambda s: bars, S)] == ["DEF"]
    dec["regime"]["level"] = "off"
    assert at.plan(L, dec, members, lambda s: bars, S) == []
    json.dumps(L)                                   # the ledger stays JSON-safe


def test_results_ahead_blocks_entry():
    bars = flat_bars(30, c=100, h=101, lo=99.5)
    dec = {"asof": "2026-10-30", "regime": {"level": "on"}, "hot": [],
           "breakouts": ["ABC"], "pullbacks": [], "ipos": [], "weekly": [], "htf": []}
    assert at.shortlist(dec, {"ABC": member(ev="2026-11-05 Results")}, lambda s: bars, S) == []


def test_settings_validation(tmp_path, monkeypatch):
    import paper_trade
    monkeypatch.setattr(paper_trade, "SETTINGS", str(tmp_path / "s.json"))
    s = paper_trade.save_settings({"risk_pct": 1.0, "max_positions": 5})
    assert s["risk_pct"] == 1.0 and s["max_positions"] == 5 and s["max_orders"] == at.DEFAULTS["max_orders"]
    with pytest.raises(ValueError):
        paper_trade.save_settings({"risk_pct": 10})
    with pytest.raises(ValueError):
        paper_trade.save_settings({"cash": 1})


def test_inr():
    import paper_trade
    assert paper_trade.inr(512300) == "₹5,12,300"
    assert paper_trade.inr(-950) == "−₹950"
    assert paper_trade.inr(12345678) == "₹1,23,45,678"


def test_api_autotrade(client, tmp_path, monkeypatch):
    import paper_trade
    monkeypatch.setattr(paper_trade, "SETTINGS", str(tmp_path / "s.json"))
    monkeypatch.setattr(paper_trade, "LEDGER", str(tmp_path / "l.json"))
    monkeypatch.setattr(paper_trade, "REPLAY", str(tmp_path / "r.json"))
    r = client.get("/api/autotrade")
    assert r.status_code == 200 and r.json()["ledger"] is None
    r = client.put("/api/autotrade/settings", json={"risk_pct": 0.5}, headers={"X-NSE-RS": "1"})
    assert r.status_code == 200 and r.json()["settings"]["risk_pct"] == 0.5
    r = client.put("/api/autotrade/settings", json={"risk_pct": 9}, headers={"X-NSE-RS": "1"})
    assert r.status_code == 400


def test_equal_sizing_ignores_the_stop():
    E = {**S, "sizing": "equal", "max_position_pct": 25}
    near = {"trig": 100.0, "stop": 99.0, "limit": 100.0}
    far = {"trig": 100.0, "stop": 90.0, "limit": 100.0}
    assert at.size(near, 400000, "on", E)[0] == at.size(far, 400000, "on", E)[0] == 1000
    assert at.size(far, 400000, "on", E)[1] == 10000.0


def test_progressive_exposure():
    P = {**S, "progressive": True}
    L = at.new_ledger(P)
    assert at.streak_mult(L, P) == 1.0                              # too few trades
    L["trades"] = [{"r": 1.5}] * 4
    assert at.streak_mult(L, P) == P["prog_up"]
    L["trades"] = [{"r": -1.0}] * 4
    assert at.streak_mult(L, P) == P["prog_down"]
    row = {"trig": 100.0, "stop": 95.0, "limit": 101.0}
    assert at.size(row, 500000, "on", P, 0.5)[0] == at.size(row, 500000, "on", P)[0] // 2


def test_exit_results_within_handles_weekend():
    # Friday 2026-12-18 → Monday 2026-12-21 is 1 trading day (exits Friday)
    assert at.exit_results_within("2026-12-21 Results", "2026-12-18", 2)
    assert at.exit_results_within("2026-12-22 Results", "2026-12-18", 2)
    assert not at.exit_results_within("2026-12-23 Results", "2026-12-18", 2)
    assert not at.exit_results_within("2026-12-21 Fund raising", "2026-12-18", 2)


def test_partial_exit_records_weighted_average_exit_price():
    L = ledger_with_order()
    run_day(L, "2026-11-03", {"ABC": (100.5, 101.0, 99.0)})
    run_day(L, "2026-11-04", {"ABC": (109.0, 111.0, 104.0)}, ema=100)  # 50 @ 110
    run_day(L, "2026-11-05", {"ABC": (104.0, 106.0, 103.0)}, ema=105)  # 50 @ 104
    t = L["trades"][0]
    assert t["exit"] == 107.0 and t["pnl"] == 700


def test_corporate_action_jump_skips_stop_check():
    L = ledger_with_order()
    run_day(L, "2026-11-03", {"ABC": (100.5, 101.0, 99.0)})
    run_day(L, "2026-11-04", {"ABC": (50.0, 51.0, 49.0)}, ema=48)  # -50% demerger/split
    assert L["positions"] and not L["trades"]
    assert L["events"][-1]["t"] == "skip" and "corporate-action" in L["events"][-1]["reason"]


def test_by_setup_summarises_all_trades():
    L = {"trades": [
        {"kind": "htf", "pnl": 1000, "r": 2.0},
        {"kind": "htf", "pnl": -500, "r": -1.0},
        {"kind": "breakout", "pnl": 300, "r": 0.6},
    ]}
    rows = at.by_setup(L)
    assert rows[0] == {"k": "htf", "n": 2, "pnl": 500, "r": 0.5, "won": 0.5}
    assert rows[1] == {"k": "breakout", "n": 1, "pnl": 300, "r": 0.6, "won": 1.0}


def test_private_files_written_0600(tmp_path, monkeypatch):
    import paper_trade
    p = tmp_path / "s.json"
    monkeypatch.setattr(paper_trade, "SETTINGS", str(p))
    paper_trade.save_settings({"risk_pct": 0.8})
    assert p.stat().st_mode & 0o777 == 0o600


def test_compose_includes_caught_up_events():
    import paper_trade
    L = at.new_ledger(S)
    L["asof"] = "2026-11-05"
    L["regime"] = "on"
    L["events"] = [
        {"t": "buy", "date": "2026-11-04", "sym": "ABC", "qty": 10, "px": 100.0, "stop": 95.0},
        {"t": "skip", "date": "2026-11-05", "sym": "DEF", "reason": "gapped"},
    ]
    msg = paper_trade.compose(L, S)
    assert "Since last plan" in msg and "2026-11-04" in msg and "ABC" in msg and "DEF" in msg


def test_htf_missing_pivot_returns_none():
    bars = flat_bars(20, c=100, h=101, lo=99)
    assert at.levels("htf", member(htf={"bo": None}), bars, S) is None


def test_autotrade_viewer_is_forbidden(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from backend import auth
    import backend.main as m
    monkeypatch.setenv("NSE_RS_USERS", str(tmp_path / "users.json"))
    monkeypatch.setenv("NSE_RS_SECRET", "test-secret-with-good-length")
    monkeypatch.setenv("NSE_RS_AUTH", "1")
    monkeypatch.setenv("NSE_RS_COOKIE_SECURE", "0")
    auth._fails.clear()
    auth.set_user("guest", "viewer password 1", "viewer")
    with TestClient(m.app) as c:
        h = {"X-NSE-RS": "1"}
        r = c.post("/api/auth/login", json={"username": "guest", "password": "viewer password 1"}, headers=h)
        assert r.status_code == 200
        assert c.get("/api/auth/me").json()["can"]["view_autotrade"] is False
        assert c.get("/api/autotrade").status_code == 403
        assert c.put("/api/autotrade/settings", json={"risk_pct": 0.5}, headers=h).status_code == 403
        assert c.get("/api/watchlist").status_code == 403
        assert c.get("/api/pipeline-status").status_code == 403
