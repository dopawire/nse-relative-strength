// The paper auto-trader (paper_trade.py): tonight's orders, open positions,
// closed trades, the equity curve, a one-year replay and the sizing settings.
import { useEffect, useState, type ReactNode } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { putAutotradeSettings, useAutotrade } from '../api/client';
import type { AtEvent, AtOrder, AtSettings, AtTrade } from '../api/types';
import { fmtDate, fmtDay, fmtPrice, shortName } from '../lib/format';
import { REGIME } from '../lib/decide';
import { useApp } from '../components/AppContext';
import { Card, Empty, ErrorBox, EvBadge, Kpi, Loading, PageHeader, StockCell, Tone } from '../components/ui';
import { LineChart } from '../components/charts';

const KIND: Record<string, string> = { htf: 'High tight flag', breakout: 'Breakout', ipo: 'IPO base', weekly: 'Weekly trend', pullback: 'Pullback' };
const inr = (v: number | null | undefined) => (v == null ? '—'
  : `${v < 0 ? '−' : ''}₹${Math.abs(v).toLocaleString('en-IN', { maximumFractionDigits: 0 })}`);
const rTxt = (r: number | null | undefined) => (r == null ? '—' : `${r >= 0 ? '+' : '−'}${Math.abs(r).toFixed(2)}R`);
const RTone = ({ r }: { r: number | null | undefined }) => <span className={r == null ? 'muted' : r >= 0 ? 'pos' : 'neg'}>{rTxt(r)}</span>;

function Table({ head, children, testid }: { head: [string, string?, boolean?][]; children: ReactNode; testid?: string }) {
  return <div className="tbl-wrap"><table className="tbl" data-testid={testid}>
    <thead><tr>{head.map(([h, tip, r]) => <th key={h} title={tip} className={r ? 'r' : ''}>{h}</th>)}</tr></thead>
    <tbody>{children}</tbody></table></div>;
}

function Orders({ orders }: { orders: AtOrder[] }) {
  const { openStock } = useApp();
  return <Table testid="at-orders" head={[['#'], ['Stock'], ['Setup'], ['Buy above', 'stop-limit buy for the next session: triggers on a trade at this price, pays at most the limit underneath', true],
    ['Stop', 'stop-loss once filled · % under the trigger', true], ['Shares', '', true], ['Value', '', true],
    ['Risk', '₹ lost if the stop hits = shares × (trigger − stop)', true], ['To trigger', 'how far above the last close the trigger sits', true]]}>
    {orders.map((o, i) => <tr key={o.sym} className="clickable" onClick={() => openStock(o.sym)}>
      <td><span className="rank">{i + 1}</span></td>
      <td><StockCell name={shortName(o.n)} sym={o.sym} extra={<><EvBadge ev={o.ev} /></>} /></td>
      <td><span className="tag accent">{KIND[o.kind] ?? o.kind}</span>{o.why.slice(1).map(w => <span key={w} className="tag plain">{w}</span>)}
        <span className="sub2" title={`score ${o.score}`}>{o.note}</span></td>
      <td className="r tnum">{fmtPrice(o.trig)}<span className="sub2">limit {fmtPrice(o.limit)}</span></td>
      <td className="r tnum">{fmtPrice(o.stop)}<span className="sub2">−{o.risk_pct.toFixed(1)}%</span></td>
      <td className="r tnum">{o.qty}</td>
      <td className="r tnum">{inr(o.value)}{o.funded === false && <span className="sub2" title="the cash runs out before this one: it fills only if an earlier order doesn't">if cash frees up</span>}</td>
      <td className="r tnum">{inr(o.risk)}</td>
      <td className="r tnum">+{o.dist_pct.toFixed(1)}%</td>
    </tr>)}
  </Table>;
}

function Trades({ trades, testid }: { trades: AtTrade[]; testid?: string }) {
  const { openStock } = useApp();
  return <Table testid={testid} head={[['Stock'], ['Setup'], ['Bought', '', true], ['Sold', '', true], ['Days', 'sessions held', true],
    ['P&L', '', true], ['R', 'profit ÷ the risk taken at entry', true], ['Exit']]}>
    {trades.map((t, i) => <tr key={`${t.sym}-${t.entry_date}-${i}`} className="clickable" onClick={() => openStock(t.sym)}>
      <td><StockCell name={shortName(t.n ?? t.sym)} sym={t.sym} /></td>
      <td className="soft nowrap">{KIND[t.kind] ?? t.kind}</td>
      <td className="r tnum">{fmtPrice(t.entry)}<span className="sub2">{fmtDay(t.entry_date)}</span></td>
      <td className="r tnum">{fmtPrice(t.exit)}<span className="sub2">{fmtDay(t.exit_date)}</span></td>
      <td className="r tnum">{t.days}</td>
      <td className="r tnum"><span className={t.pnl >= 0 ? 'pos' : 'neg'}>{inr(t.pnl)}</span><span className="sub2"><Tone v={t.ret_pct} /></span></td>
      <td className="r tnum"><RTone r={t.r} /></td>
      <td className="soft">{t.reason}</td>
    </tr>)}
  </Table>;
}

const evLine = (e: AtEvent) => e.t === 'buy'
  ? <>Bought <b>{e.sym}</b> {e.qty} @ {fmtPrice(e.px)} · stop {fmtPrice(e.stop)}</>
  : e.t === 'sell'
    ? <>Sold <b>{e.sym}</b> {e.qty} @ {fmtPrice(e.px)} · {e.reason} · <span className={(e.pnl ?? 0) >= 0 ? 'pos' : 'neg'}>{inr(e.pnl)}</span></>
    : <><b>{e.sym}</b> not bought — {e.reason}</>;

function bySetup(trades: AtTrade[]) {
  const g: Record<string, AtTrade[]> = {};
  trades.forEach(t => { (g[t.kind] ??= []).push(t); });
  return Object.entries(g).map(([k, ts]) => ({
    k, n: ts.length, pnl: ts.reduce((a, t) => a + t.pnl, 0),
    r: ts.reduce((a, t) => a + (t.r ?? 0), 0) / ts.length, won: ts.filter(t => t.pnl > 0).length / ts.length,
  })).sort((a, b) => b.pnl - a.pnl);
}

function regimeSizeTxt(m: number) {
  return m <= 0 ? 'no entries' : m >= 1 ? 'full size' : `${m}× size`;
}

function SettingsForm({ s }: { s: AtSettings }) {
  const qc = useQueryClient();
  const toStr = (x: AtSettings) => ({
    capital: String(x.capital), risk_pct: String(x.risk_pct), max_positions: String(x.max_positions),
    max_orders: String(x.max_orders), max_orders_mixed: String(x.max_orders_mixed),
    max_position_pct: String(x.max_position_pct),
  });
  const [v, setV] = useState(() => toStr(s));
  const [msg, setMsg] = useState<string | null>(null);
  useEffect(() => { setV(toStr(s)); }, [s.capital, s.risk_pct, s.max_positions, s.max_orders, s.max_orders_mixed, s.max_position_pct]);
  const field = (k: keyof ReturnType<typeof toStr>, label: string, step: number, tip: string) =>
    <label className="at-field" title={tip}><span>{label}</span>
      <input className="input" type="number" step={step} value={v[k]} onChange={e => setV({ ...v, [k]: e.target.value })} /></label>;
  const save = async () => {
    const payload = {
      capital: Number(v.capital), risk_pct: Number(v.risk_pct), max_positions: Number(v.max_positions),
      max_orders: Number(v.max_orders), max_orders_mixed: Number(v.max_orders_mixed),
      max_position_pct: Number(v.max_position_pct),
    };
    if (Object.values(payload).some(n => !Number.isFinite(n))) { setMsg('Please enter valid numbers.'); return; }
    try { await putAutotradeSettings(payload); setMsg('Saved — used from the next evening’s plan.'); await qc.invalidateQueries({ queryKey: ['autotrade'] }); }
    catch (e) { setMsg(e instanceof Error ? e.message : String(e)); }
  };
  return <>
    <div className="at-form">
      {field('capital', 'Starting capital ₹', 10000, 'the paper account’s starting cash — applies when the account is reset (python paper_trade.py --reset)')}
      {field('risk_pct', 'Risk per trade %', 0.05, `share of equity lost if a stop hits (Risk-on: ${regimeSizeTxt(s.regime_mult.on)}, Mixed: ${regimeSizeTxt(s.regime_mult.mixed)}, Risk-off: ${regimeSizeTxt(s.regime_mult.off)})`)}
      {field('max_positions', 'Max open positions', 1, '')}
      {field('max_orders', 'Orders a night', 1, 'shortlist size in a Risk-on market')}
      {field('max_orders_mixed', 'Orders a night (Mixed)', 1, 'shortlist size in a Mixed market')}
      {field('max_position_pct', 'Max % in one stock', 1, 'caps the share count when the stop is very tight')}
    </div>
    <div style={{ display: 'flex', gap: 10, alignItems: 'center', marginTop: 12 }}>
      <button className="btn primary" onClick={save} data-act="at-save">Save</button>{msg && <span className="muted">{msg}</span>}
    </div>
    <ul className="bullets">
      <li><b>Entry:</b> a stop-limit buy just above the setup’s high (10-day high, high since listing, the flag’s trigger or pivot, or today’s high for a pullback); it is not chased past +{s.limit_buffer_pct}%.</li>
      <li><b>Stop:</b> the setup’s low, at most {s.stop_adr} ADR under the trigger (pullbacks {s.pullback_stop_adr ?? s.stop_adr}, high tight flags their own flag low).</li>
      <li><b>Exits:</b> at {s.target_r}× the risk the stop moves to breakeven{s.partial > 0 ? ` and ${Math.round(s.partial * 100)}% is sold` : ''}; from then on
        {s.partial > 0 ? ' the rest is' : ' the whole position is'} sold on a close under the {s.trail_ema}-day EMA, so winners run. A trade that hasn’t reached {s.target_r}R after {s.max_days} sessions is sold at the close; positions are sold before results.</li>
      <li><b>Filters:</b> no entry with results due within {s.results_days} days; Risk-on ×{s.regime_mult.on}, Mixed ×{s.regime_mult.mixed}, Risk-off ×{s.regime_mult.off} of the risk.</li>
      <li><b>Fills:</b> conservative on daily bars — gap-ups fill at the limit, gap-downs through a stop fill mid-range, a day that hits stop and target counts as the stop; {s.slippage_pct}% slippage on every fill.</li>
    </ul>
  </>;
}

export function AutoTrade() {
  const { me, openStock } = useApp();
  const q = useAutotrade();
  if (me.can.view_autotrade === false) {
    return <Empty>The paper auto-trader is restricted to administrators.</Empty>;
  }
  if (q.error) return <ErrorBox error={q.error} />;
  if (q.isLoading || !q.data) return <Loading />;
  const { ledger: L, stats: st, replay: R, settings: S } = q.data;
  const header = <PageHeader title="Auto-trader · paper"
    sub={<>Each evening it picks the next session’s orders from the Swing lists, sizes them to your risk and trades them on paper against the real prices.{L?.asof && <> As of the {fmtDate(L.asof)} close.</>}</>} />;
  const replayRows = R ? (R.by_setup ?? bySetup(R.trades)) : [];
  const replayCard = R && <Card title="Replay — the same rules over the last year" sub={`${fmtDate(R.start)} → ${fmtDate(R.asof)} · lists rebuilt for each past evening; past results dates aren’t known, so the results rules don’t apply`}>
    <div className="grid four" style={{ marginBottom: 14 }}>
      <Kpi label="Return" value={<Tone v={R.stats.ret_pct} />} sub={<>NIFTY 500 <Tone v={R.bench_ret_pct} /> · {inr(R.capital)} → {inr(R.stats.equity)}</>} />
      <Kpi label="Trades" value={R.stats.trades} sub={R.stats.win_rate == null ? '' : `${R.stats.win_rate.toFixed(0)}% won`} />
      <Kpi label="Average trade" value={<RTone r={R.stats.avg_r} />} sub="profit ÷ risk taken" />
      <Kpi label="Max drawdown" value={`−${R.stats.max_dd_pct.toFixed(1)}%`} sub="worst fall from a peak" />
    </div>
    {R.equity.length > 1 && <LineChart dates={R.equity.map(e => e[0])} height={220} fmt={v => inr(v)} testid="at-replay-chart"
      series={[{ values: R.equity.map(e => e[1]), color: 'var(--accent)', label: 'Paper account' },
        ...(R.bench.length === R.equity.length ? [{ values: R.bench.map(e => e[1]), color: 'var(--text-3)', label: 'NIFTY 500', width: 1.2 }] : [])]} />}
    <h3 style={{ fontSize: 14, margin: '18px 0 8px' }}>By setup</h3>
    <Table head={[['Setup'], ['Trades', '', true], ['P&L', '', true], ['Average', '', true], ['Won', '', true]]}>
      {replayRows.map(r => <tr key={r.k}><td>{KIND[r.k] ?? r.k}</td><td className="r tnum">{r.n}</td>
        <td className="r tnum"><span className={r.pnl >= 0 ? 'pos' : 'neg'}>{inr(r.pnl)}</span></td>
        <td className="r tnum"><RTone r={r.r} /></td><td className="r tnum">{(r.won * 100).toFixed(0)}%</td></tr>)}
    </Table>
  </Card>;

  if (!L || !st) return <>{header}
    <Empty>No paper account yet. It starts with the next evening build — or run <code>python paper_trade.py</code> now
      (and <code>python paper_trade.py --replay 250</code> to see the rules over the last year).</Empty>
    {replayCard}
    <Card title="Settings"><SettingsForm s={S} /></Card></>;

  const reg = L.regime ? REGIME[L.regime] : null;
  const today = (L.events ?? []).filter(e => e.date === L.asof);
  return <>
    {header}
    <div className="grid four">
      <Kpi testid="at-equity" label="Paper account" value={inr(st.equity)} sub={<><Tone v={st.ret_pct} /> since {fmtDate(L.start)} · cash {inr(st.cash)}</>} />
      <Kpi label="Closed trades" value={st.trades} sub={st.trades ? <>{st.win_rate?.toFixed(0)}% won · avg <RTone r={st.avg_r} /></> : 'none yet'} />
      <Kpi label="Open positions" value={`${st.open} / ${S.max_positions}`} sub={`${inr(st.open_risk)} at risk to the stops`} />
      <Kpi label="Market" value={reg ? reg.word : '—'} valueTone={L.regime ? `r-${L.regime}` as 'r-on' : undefined}
        sub={L.regime ? (S.regime_mult[L.regime] <= 0 ? 'no new entries' : S.regime_mult[L.regime] < 1 ? `${S.regime_mult[L.regime]}× size` : 'full size') : ''} />
    </div>
    {today.length > 0 && <Card title={`What happened on ${fmtDate(L.asof)}`} className="mt16">
      <ul className="bullets" style={{ marginTop: 0 }}>{today.map((e, i) => <li key={i}>{evLine(e)}</li>)}</ul></Card>}
    <Card title="Orders for the next session" count={`${L.orders.length} orders`} className="mt16" flush
      sub="Placed as day orders: what doesn’t trigger expires, and tomorrow evening’s plan replaces it.">
      {L.orders.length ? <Orders orders={L.orders} /> : <Empty>{L.regime === 'off' ? 'Risk-off market — no new entries.' : 'No setup passes tonight.'}</Empty>}
    </Card>
    <Card title="Open positions" count={`${L.positions.length}`} className="mt16" flush>
      {L.positions.length ? <Table testid="at-positions" head={[['Stock'], ['Setup'], ['Bought', '', true], ['Last', '', true], ['Open P&L', '', true],
        ['Stop', 'the stop-loss now (breakeven after the partial)', true], ['Shares', '', true], ['Held', 'sessions', true]]}>
        {L.positions.map(p => { const pnl = (p.last - p.entry) * p.qty; return <tr key={p.sym} className="clickable" onClick={() => openStock(p.sym)}>
          <td><StockCell name={shortName(p.n ?? p.sym)} sym={p.sym} /></td>
          <td className="soft nowrap">{KIND[p.kind] ?? p.kind}{p.partial && <span className="tag pos" style={{ marginLeft: 6 }} title="stop at breakeven, trailing the EMA">{S.target_r}R reached</span>}</td>
          <td className="r tnum">{fmtPrice(p.entry)}<span className="sub2">{fmtDay(p.entry_date)}</span></td>
          <td className="r tnum">{fmtPrice(p.last)}</td>
          <td className="r tnum"><span className={pnl >= 0 ? 'pos' : 'neg'}>{inr(pnl)}</span><span className="sub2"><RTone r={p.r ? (p.last - p.entry) / p.r : null} /></span></td>
          <td className="r tnum">{fmtPrice(p.stop)}</td>
          <td className="r tnum">{p.qty}{p.qty !== p.qty0 && <span className="sub2">of {p.qty0}</span>}</td>
          <td className="r tnum">{p.days}</td>
        </tr>; })}
      </Table> : <Empty>No open positions.</Empty>}
    </Card>
    {L.equity.length > 1 && <Card title="Paper account" className="mt16">
      <LineChart dates={L.equity.map(e => e[0])} series={[{ values: L.equity.map(e => e[1]), color: 'var(--accent)', label: 'Equity' }]} fmt={v => inr(v)} />
    </Card>}
    {L.trades.length > 0 && <Card title="Closed trades" count={`${L.trades.length}`} className="mt16" flush>
      <Trades trades={[...L.trades].reverse().slice(0, 100)} testid="at-trades" /></Card>}
    {replayCard && <div className="mt16">{replayCard}</div>}
    <Card title="Settings & rules" className="mt16"><SettingsForm s={S} /></Card>
    <p className="foot">Paper trading only — no orders reach a broker. Updated each evening after the build (<code>paper_trade.py</code>); a Telegram message lists the fills and the next orders when a bot is set up.</p>
  </>;
}
