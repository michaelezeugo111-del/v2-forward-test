"""Weekly report: what the paper account did, whether the log matches a fresh backtest over the same bars,
and how the forward results compare with the backtest's history (reference.json)."""
import json
import math
import os

import numpy as np
import pandas as pd

from .dukascopy import to_broker

DAY = pd.Timedelta(days=1)


def _week_end(now_b):
    """The most recent Saturday 00:00 broker time (= Friday 17:00 New York, the weekly close)."""
    d = now_b.normalize()
    while d.weekday() != 5:
        d -= DAY
    return d


def check_log(root, r):
    """Compare what was logged bar by bar with a fresh replay of all forward bars (r['out'] is that replay)."""
    p = os.path.join(root, 'logs', 'bars.csv')
    if not os.path.exists(p) or 'out' not in r:
        return 0, []
    b = pd.read_csv(p)
    b = b[b.market == r['sym']].drop_duplicates('bar_time', keep='last').set_index('bar_time')
    idx = [t.strftime('%Y-%m-%d %H:%M') for t in r['eq'].index]
    pos = {t: i for i, t in enumerate(idx)}
    n, bad = 0, []
    for t, row in b.iterrows():
        if t not in pos:
            bad.append(f"{t}: logged bar is missing from the replayed data")
            continue
        i = pos[t]
        for nm, o in r['out'].items():
            n += 1
            ls, lp, lst = int(row[f'{nm}_signal']), int(row[f'{nm}_in_trade']), row[f'{nm}_stop']
            st = o['stop'][i]
            same_stop = (np.isnan(st) and pd.isna(lst)) or (not np.isnan(st) and not pd.isna(lst) and abs(st - lst) <= 1e-4 * abs(st))
            if ls != int(o['sig'][i]) or lp != int(o['in_pos'][i]) or not same_stop:
                bad.append(f"{t} {nm}: logged signal {ls}, in trade {lp}, stop {lst}; replay {int(o['sig'][i])}, {int(o['in_pos'][i])}, {st:.5g}")
    return n, bad


def _stats(trades, risk):
    if not trades:
        return dict(n=0)
    pnl = np.array([t['pnl'] for t in trades])
    w, l = pnl[pnl > 0].sum(), -pnl[pnl <= 0].sum()
    return dict(n=len(pnl), net=pnl.sum(), win=100 * (pnl > 0).mean(), avgR=pnl.mean() / risk,
                pf=(w / l) if l > 0 else float('inf'))


def maybe_weekly(root, results, cfg, state, now, log=print):
    now_b = to_broker(pd.DatetimeIndex([pd.Timestamp(now)]))[0]
    W = _week_end(now_b)
    if state.get('last_report_week') and pd.Timestamp(state['last_report_week']) >= W:
        return None
    live = [r for r in results if 'out' in r]
    if not live or any(r['start'] >= W for r in live):
        return None
    ready = all(r['through'] >= W for r in live) or now_b >= W + pd.Timedelta(hours=36)
    if not ready:
        return None
    ref = {}
    rp = os.path.join(root, 'reference.json')
    if os.path.exists(rp):
        ref = json.load(open(rp))
    ws = W - pd.Timedelta(days=5)
    L = [f"# v2 forward test: week of {ws:%b %d} to {W - DAY:%b %d, %Y}", "",
         "Paper trading only. Times are broker time (New York + 7h). Each market has its own "
         f"${cfg['account_size']:,.0f} paper account risking {cfg['risk_per_signal_set_pct']}% per signal set.", ""]
    summary = []
    for r in live:
        eq, out, risk_sys = r['eq'], r['out'], r['risk_total'] / len(r['out'])
        e_end = eq[eq.index < W]
        e_start = eq[eq.index < ws]
        wk_pnl = (e_end.iloc[-1] if len(e_end) else 0.0) - (e_start.iloc[-1] if len(e_start) else 0.0)
        tr = [dict(t, system=nm) for nm, o in out.items() for t in o['trades'] if t['exit_time'] < W]
        tw = [t for t in tr if t['exit_time'] >= ws]
        weeks = max((min(W, eq.index[-1] + pd.Timedelta(hours=4)) - r['start']) / pd.Timedelta(days=7), 1 / 7)
        s = _stats(tr, risk_sys)
        n_chk, bad = check_log(root, r)
        L += [f"## {r['name']}", "",
              f"- **This week:** ${wk_pnl:+,.2f}, {len(tw)} trades closed",
              f"- **Since start ({r['start']:%Y-%m-%d}, {weeks:.1f} weeks):** ${(e_end.iloc[-1] if len(e_end) else 0):+,.2f}, "
              f"{s['n']} closed trades" + (f", win rate {s['win']:.0f}%, average {s['avgR']:+.2f}R per trade" if s['n'] else ""),
              f"- **Log against a fresh backtest of the same bars:** " +
              ("all " + f"{n_chk} bar-and-system decisions match" if not bad else f"{len(bad)} of {n_chk} differ (listed below)"), ""]
        rf = ref.get(r['sym'])
        if rf:
            exp = rf['weekly_mean'] * weeks
            band = 2 * rf['weekly_std'] * math.sqrt(weeks)
            fwd = e_end.iloc[-1] if len(e_end) else 0.0
            verdict = 'inside' if abs(fwd - exp) <= band else 'OUTSIDE'
            L += [f"Against the backtest ({rf['period']}, same costs):", "",
                  "| | Forward so far | Backtest |", "|---|---|---|",
                  f"| P&L | ${fwd:+,.0f} | ${exp:+,.0f} expected, 95% range ${exp - band:+,.0f} to ${exp + band:+,.0f} |",
                  f"| Trades | {s['n']} | {rf['trades_per_week'] * weeks:.1f} expected |",
                  f"| Win rate | {s.get('win', float('nan')):.0f}% | {rf['win_rate']:.0f}% |",
                  f"| Average trade | {s.get('avgR', float('nan')):+.2f}R | {rf['avg_R']:+.2f}R |", "",
                  f"The forward P&L is {verdict} the range the backtest would give over {weeks:.1f} weeks.", ""]
            summary.append(f"{r['name']}: week ${wk_pnl:+,.0f}, total ${fwd:+,.0f} ({verdict} backtest range)")
        if tw:
            L += ["| System | Entry | Exit | Reason | P&L | R |", "|---|---|---|---|---|---|"]
            L += [f"| {t['system']} | {t['entry_time']:%m-%d %H:%M} @ {t['entry']:.5g} | {t['exit_time']:%m-%d %H:%M} @ {t['exit']:.5g} | "
                  f"{t['reason']} | ${t['pnl']:+,.2f} | {t['R']:+.2f} |" for t in tw]
            L.append("")
        opens = [(nm, o['open']) for nm, o in out.items() if o['open'] is not None]
        if opens:
            L += ["Open at the end of the week: " + "; ".join(
                f"{nm} since {op['entry_time']:%m-%d} at {op['entry']:.5g}, stop {op['stop']:.5g}" for nm, op in opens), ""]
        if bad:
            L += ["Differences:", ""] + [f"- {x}" for x in bad[:30]] + [""]
    if state.get('mismatches'):
        L += [f"**Warning:** {state['mismatches']} trade mismatch(es) logged so far (logs/events.csv).", ""]
    os.makedirs(os.path.join(root, 'reports'), exist_ok=True)
    path = os.path.join(root, 'reports', f"week-{(W - DAY):%Y-%m-%d}.md")
    with open(path, 'w') as f:
        f.write("\n".join(L))
    state['last_report_week'] = str(W)
    log(f"weekly report written: {path}")
    return path
