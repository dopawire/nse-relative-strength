"""One-page printable daily digest (daily_report.html)."""
import html as _html


def write_daily_report(path, meta, breadth, levels, ipo):
    """One-page printable HTML digest of today's snapshot."""
    esc = lambda v: _html.escape(str(v), quote=True)  # noqa: E731

    def pct(v):
        return f"{v * 100:.0f}%"
    macro = next((it for key, _l, items in levels if key == "macro"
                  for it in items), None)
    sector = [it for key, _l, items in levels if key == "sector" for it in items]
    rows = "".join(
        f"<tr><td>{esc(g['name'])}</td><td>{pct(g['pct'])}</td>"
        f"<td>{esc(g['n'])}</td></tr>"
        for g in sorted(sector, key=lambda x: -x["pct"])[:10])
    bot = "".join(
        f"<tr><td>{esc(g['name'])}</td><td>{pct(g['pct'])}</td>"
        f"<td>{esc(g['n'])}</td></tr>"
        for g in sorted(sector, key=lambda x: x["pct"])[:5])
    breadth = breadth or {}              # breadth calc can fail / lack history
    osc = breadth.get("osc") or []
    latest = f"{osc[-1]:+.1f}" if osc else "n/a"
    div = breadth.get("divergence") or {"state": "none"}
    src = meta.get("src") or {}
    html = f"""<!doctype html><meta charset="utf-8">
<title>NSE RS daily digest — {esc(meta['drange'])}</title>
<style>body{{font:14px system-ui;max-width:780px;margin:24px auto;padding:0 16px;color:#222}}
h1{{font-size:20px}} h2{{font-size:15px;margin-top:22px}}
table{{border-collapse:collapse}} td,th{{border:1px solid #ddd;padding:5px 12px;font-size:13px}}
.num{{font-variant-numeric:tabular-nums}} .muted{{color:#777;font-size:12px}}</style>
<h1>NSE Relative Strength — daily digest</h1>
<p class="muted">{esc(meta['gen'])} · window {esc(meta['drange'])} · {esc(meta['n_window'])}/{esc(meta['n_stocks'])} stocks in view</p>
<h2>Market breadth</h2>
<p>Latest oscillator: <b>{esc(latest)}</b> · divergence: <b>{esc(div['state'])}</b>
{esc(div.get('note', ''))}</p>
<h2>Macro RS_STS%</h2>
<p>{esc(macro['name']) if macro else '—'}: <b>{pct(macro['pct']) if macro else '—'}</b>
(macro group RS ranking)</p>
<h2>Strongest sectors (RS_STS%)</h2>
<table><tr><th>Sector</th><th>RS%</th><th>n</th></tr>{rows}</table>
<h2>Weakest sectors</h2>
<table><tr><th>Sector</th><th>RS%</th><th>n</th></tr>{bot}</table>
<h2>New listings awaiting first ranking</h2>
<p>{len(ipo)} stock(s): {esc(', '.join(i['s'] for i in ipo[:12]) or 'none')}</p>
<h2>Data provenance</h2>
<p class="muted">{len(src)} date(s) not from Yahoo daily bars:
{esc(', '.join(f'{d} ({s})' for d, s in sorted(src.items())[:8]) or 'all Yahoo')}</p>
"""
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(html)
    return path


