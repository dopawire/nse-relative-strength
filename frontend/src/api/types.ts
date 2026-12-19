// Shapes of the FastAPI responses (backend/main.py, backend/models.py).

export interface IpoWatch {
  n: string; s: string; first: string; days: number;
  base: number | null; ltp: number; ret: number | null; bret: number | null; xret: number | null;
  uc?: boolean; eta: number;
  dates?: string[]; rs?: number[]; ema21?: number[];
}

export interface Meta {
  benchmark: string; window: number; drange: string; generated: string;
  n_stocks: number; n_groups_per_level: number[]; n_window: number;
  excluded: string[]; illiquid: string[]; src: Record<string, string>; ipo: IpoWatch[]; window_dates?: string[];
}

export interface LevelSummary { key: string; label: string; n_groups: number }

export interface IpoInfo { d: string; p: number | null; n: number; g: number | null; x: number | null }
export interface WeeklyInfo { s: number; d: number | null; u: number; n: number }
export interface HtfInfo {
  p: number; g: number; pw: number; fd: number; fw: number; dist: number;
  dry: number | null; bo: number | null; et: number | null; es: number | null; eb: number | null;
  vx: number | null; uc?: 0 | 1 | null; bod?: string | null; ebd?: string | null;
}

export interface HtfRadarInfo {
  p: number; g: number; pw: number; fd: number; fw: number; dist: number; pole: number; rest: number; deep: number;
}

// flat-top base coiled under its line (maths.flat_base): p = the line (the
// buy-stop), dist = last close vs it (%), cv = coil volume ÷ the base's
export interface FlatBaseInfo {
  p: number; n: number; tch: number; dp: number; adv: number; ma: number; stop: number;
  dist: number; cv?: number | null;
}

export interface Member {
  n: string; s: string; r: number[]; p: number; e: number[]; b: number;
  d?: number | null; l?: number | null; h: number | null; a: number | null; nw?: number | null;
  m1?: number | null; m3?: number | null; d1?: number | null; w1?: number | null;
  cap?: string | null; tv?: number | null; rr?: number | null; vr?: number | null; vd?: number | null;
  tt?: number | null; dl?: number | null; dla?: number | null; ev?: string | null;
  ipo?: IpoInfo | null; wk?: WeeklyInfo | null; htf?: HtfInfo | null; htr?: HtfRadarInfo | null;
  fbd?: FlatBaseInfo | null; fbw?: FlatBaseInfo | null;
}

export interface Group { id: number; name: string; n: number; pct: number; dp?: number | null; r: number[]; members: Member[] }
export interface Level { key: string; label: string; groups: Group[] }

export interface MacroBreadth { name: string; dates: string[]; osc: number[]; latest: number }
export interface Breadth {
  dates: string[]; osc: number[]; n: number; latest: number; span: string;
  macros: MacroBreadth[]; divergence: { state?: string; note?: string }; market: Record<string, unknown>;
}

export interface Rotation { dates: string[]; groups: { name: string; rs: number[] }[] }

export interface FlowMonth { m: string; fb: number; fs: number; fii: number; db: number; ds: number; dii: number; to?: string | null }
export interface FlowDay { d: string; fii: number; dii: number; fb?: number | null; fs?: number | null; db?: number | null; ds?: number | null }
export interface Flows { months: FlowMonth[]; days: FlowDay[]; asof: string | null; src: string }

export interface StockDetail { sym: string; name: string; dates: string[]; rs: number[]; ema21: number[]; ltp: number; rse: number }

export type RegimeLevel = 'on' | 'mixed' | 'off';
export interface RegimeCheck { t: string; ok: boolean | null; v: string }
export interface GroupRow {
  name: string; quad: 'Leading' | 'Improving' | 'Weakening' | 'Lagging'; score: number;
  m1: number | null; m3: number | null; w1?: number | null; rel1: number | null; rel3?: number | null;
  p50: number | null; lead: number; nearHi?: number | null; inds?: string[]; leaders?: string[]; sector?: string; n?: number;
}
export interface Decide {
  asof: string;
  regime: { level: RegimeLevel; pass: number; known: number; checks: RegimeCheck[] };
  base: { m1: number | null; m3: number | null };
  sectors: GroupRow[]; industries: GroupRow[]; caps: GroupRow[];
  focus: string[]; turning: string[]; avoid: string[]; cap: string | null;
  lead_ind: string[]; hot: string[];
  breakouts: string[]; pullbacks: string[]; extended: string[]; ipos: string[]; weekly: string[]; htf: string[];
  htf_radar?: { s: string; miss: string[] }[];
  fb_daily?: string[]; fb_weekly?: string[];
  fb_rules?: { minRS: number; quiet: number; daily: Record<string, number>; weekly: Record<string, number> };
  rules: Record<string, number | number[]>;
  ipo_rules: Record<string, number>; weekly_rules: Record<string, number>;
  htf_rules: Record<string, number | number[]>;
  tags: Record<string, string[]>;
}

export interface ListStat { n: number; ret: number; ex: number; hit: number }
export interface EdgeStat { n: number; avg: number; hit: number }
export interface TrackHorizon {
  days: number; focus: EdgeStat | null; avoid: EdgeStat | null; cap: EdgeStat | null;
  brk: ListStat | null; pb: ListStat | null; ipo: ListStat | null; wkl: ListStat | null; htf: ListStat | null;
  regime: Record<string, { n: number; nifty: number; up: number }>;
  brk_regime: Record<string, { n: number; ex: number; hit: number }>;
}
export interface TrackRow {
  date: string; bt?: boolean; regime: RegimeLevel; focus: string[]; cap: string | null;
  h: Record<string, { focus?: number | null } & Record<string, unknown>>;
}
export interface Track { n?: number; since?: string; live_since?: string | null; rows?: TrackRow[]; summary?: Record<string, TrackHorizon> }

export interface Me {
  user: string; role: 'admin' | 'viewer'; auth: boolean;
  can: { update_prices: boolean; refresh_stocks: boolean; edit_watchlist: boolean; view_autotrade?: boolean };
}

export interface PipelineStatus {
  running: boolean; task: string | null; started_at: string | null; finished_at: string | null;
  last_result: string | null; last_output: string;
}

// ---- paper auto-trader (/api/autotrade)
export type Regime = 'on' | 'mixed' | 'off';
export interface AtOrder {
  sym: string; n: string; kind: string; trig: number; stop: number; limit: number; close: number; note: string;
  risk_pct: number; dist_pct: number; score: number; why: string[]; rr: number | null; adr: number | null;
  ev: string | null; industry: string | null; qty: number; risk: number; value: number; funded?: boolean;
}
export interface AtPosition {
  sym: string; n: string | null; kind: string; entry_date: string; entry: number; qty: number; qty0: number;
  stop: number; stop0: number; r: number; partial: boolean; days: number; last: number; realised: number;
}
export interface AtTrade {
  sym: string; n: string | null; kind: string; entry_date: string; entry: number; exit_date: string; exit: number;
  qty: number; pnl: number; r: number | null; ret_pct: number; days: number; reason: string;
}
export interface AtEvent { t: 'buy' | 'sell' | 'skip'; date: string; sym: string; qty?: number; px?: number; stop?: number; reason?: string; pnl?: number }
export interface AtStats {
  equity: number; ret_pct: number; trades: number; win_rate: number | null; avg_r: number | null;
  max_dd_pct: number; open: number; open_risk: number; cash: number;
}
export interface AtLedger {
  start: string | null; capital: number; cash: number; asof: string | null; regime: Regime | null;
  orders: AtOrder[]; positions: AtPosition[]; trades: AtTrade[]; equity: [string, number][];
  events: AtEvent[]; history?: AtEvent[];
}
export interface AtSettings {
  capital: number; risk_pct: number; max_positions: number; max_orders: number; max_orders_mixed: number;
  max_position_pct: number; enabled: boolean; regime_mult: Record<Regime, number>; stop_adr: number;
  pullback_stop_adr?: number; target_r: number; partial: number; trail_ema: number; max_days: number;
  results_days: number; exit_before_results?: number; limit_buffer_pct: number; slippage_pct: number;
  max_stop_pct?: number; max_trigger_adr?: number; sizing?: string; progressive?: boolean;
}
export interface AtSetupRow { k: string; n: number; pnl: number; r: number; won: number }
export interface AtReplay {
  start: string; asof: string; capital: number; stats: AtStats; by_setup?: AtSetupRow[]; bench_ret_pct: number | null;
  equity: [string, number][]; bench: [string, number][]; trades: AtTrade[];
}
export interface Autotrade { settings: AtSettings; ledger: AtLedger | null; stats: AtStats | null; replay: AtReplay | null }
