"""One run of the v2 forward tester. The scheduler calls `python -m fwd.run` every hour.

Each run: fetch any new hourly prices (OANDA's from public GitHub data, then Dukascopy's once OANDA's stop; see fallback.py) -> build the completed H4 bars -> replay the v2 rules over every bar since the
forward start (so a late or missed run changes nothing) -> append what is new to the logs -> rewrite STATUS.md ->
write the weekly report once a week is complete.

Files written (all plain CSV/Markdown so they can be read on GitHub):
  logs/bars.csv     one row per market per completed H4 bar: prices, equity, and for each system its signal,
                    whether it is in a trade and its stop, exactly as known when the bar closed
  logs/events.csv   buy signals, buys, sells, and any mismatch found when a later run recomputes the past
  logs/trades.csv   one row per closed trade, with cost, swap, P&L and R
  STATUS.md         open positions, stops to place, pending buys, equity
  reports/          weekly reports
  state/state.json  forward start per market, last bar logged, last weekly report
"""
import argparse
import csv
import datetime as dt
import json
import os
import sys
import tomllib

import numpy as np
import pandas as pd

from . import strategy as S
from .dukascopy import DukascopySource, to_broker
from .fallback import FallbackSource
from .oanda_github import OandaGithubSource

AGG = {'open': 'first', 'high': 'max', 'low': 'min', 'close': 'last', 'volume': 'sum'}
H4 = pd.Timedelta(hours=4)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

BAR_COLS = ['logged_at_utc', 'market', 'bar_time', 'open', 'high', 'low', 'close', 'equity'] + \
    [f"{s}_{k}" for s in [S.sys_name(*x) for x in S.SYSTEMS] for k in ('signal', 'in_trade', 'stop')]
EVENT_COLS = ['logged_at_utc', 'market', 'bar_time', 'system', 'event', 'price', 'stop', 'detail']
TRADE_COLS = ['logged_at_utc', 'market', 'system', 'entry_time', 'entry', 'initial_stop', 'size_mult', 'units',
              'exit_time', 'exit', 'reason', 'cost', 'swap', 'pnl', 'R']


def bars(h1, through):
    """Completed H4 and daily bars in broker time. A bar counts only once every hour in it is final."""
    h1 = h1[h1.index < through]
    h4 = h1.resample('4h').agg(AGG).dropna()
    h4 = h4[h4.index + H4 <= through]
    d1 = h1.resample('1D').agg(AGG).dropna()
    return h4, d1


def _append(path, cols, rows):
    if not rows:
        return
    new = not os.path.exists(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'a', newline='') as f:
        w = csv.DictWriter(f, fieldnames=cols)
        if new:
            w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, '') for k in cols})


def _fmt(x, nd=2):
    if x is None or (isinstance(x, float) and np.isnan(x)):
        return ''
    return round(float(x), nd)


def _t(ts):
    return pd.Timestamp(ts).strftime('%Y-%m-%d %H:%M')


def load_cfg(root):
    with open(os.path.join(root, 'config.toml'), 'rb') as f:
        return tomllib.load(f)


def process_market(sym, mkt, cfg, state, src, now, root, stamp, log):
    fails = state.setdefault('fetch_failures', {})
    fetch_error = None
    try:
        src.update(now)
        fails[sym] = 0
    except Exception as e:   # carry on with the cached prices, but the run will end as failed (GitHub emails you)
        fails[sym] = fails.get(sym, 0) + 1
        fetch_error = f"price fetch failed ({fails[sym]} runs in a row): {e}"
        log(f"{sym}: {fetch_error}")
    if src.through() is None:
        return dict(sym=sym, name=mkt.get('name', sym), note=f"error: no prices yet. {fetch_error}", error=True)
    h1, through = src.h1()
    h4, d1 = bars(h1, through)
    res = dict(sym=sym, name=mkt.get('name', sym), through=through, last_bar=h4.index[-1] if len(h4) else None)
    if fetch_error:
        res.update(error=True, fetch_error=fetch_error)
    if len(h4) < S.SMA_N + 100 or len(d1) < 300:
        res['note'] = f"not enough history yet ({len(h4)} H4 bars, {len(d1)} days)"
        return res
    start = state['start'].get(sym)
    if start is None:
        start = h4.index[-1] + H4 if cfg['start'] == 'auto' else pd.Timestamp(cfg['start'])
        state['start'][sym] = str(pd.Timestamp(start))
        log(f"{sym}: forward test starts at bar {start}")
    start = pd.Timestamp(start)
    res['start'] = start
    if h4.index[-1] < start:
        res['note'] = (f"waiting for the first bar ({_t(start)} broker time). Prices arrive about once a day, "
                       "usually a few hours after the 17:00 New York close")
        return res
    risk_total = cfg['account_size'] * cfg['risk_per_signal_set_pct'] / 100.0
    out, eq = S.run_market(h4, d1, mkt, start, risk_total)
    idx = eq.index
    last = state['last_bar'].get(sym)
    new = np.where(idx > pd.Timestamp(last))[0] if last else np.arange(len(idx))
    bar_rows, ev = [], []
    for i in new:
        r = dict(logged_at_utc=stamp, market=sym, bar_time=_t(idx[i]), open=h4.open.loc[idx[i]],
                 high=h4.high.loc[idx[i]], low=h4.low.loc[idx[i]], close=h4.close.loc[idx[i]], equity=_fmt(eq.iloc[i]))
        for nm, o in out.items():
            r[f"{nm}_signal"] = int(o['sig'][i])
            r[f"{nm}_in_trade"] = int(o['in_pos'][i])
            r[f"{nm}_stop"] = _fmt(o['stop'][i], 5)
            if o['sig'][i] == 1:
                if o['in_pos'][i]:
                    ev.append(dict(event='buy signal ignored', detail='already in a trade'))
                else:
                    ev.append(dict(event='BUY SIGNAL', price=_fmt(h4.close.loc[idx[i]], 5),
                                   stop=_fmt(o['sl'][i], 5),
                                   detail=f"buy at next bar's open, stop {o['sl'][i]:.5g} below the fill, size x{o['rm'][i]:.2f}"))
                ev[-1].update(bar_time=_t(idx[i]), system=nm)
        bar_rows.append(r)
    newset = set(new.tolist())
    for nm, o in out.items():
        for t in o['trades']:
            if t['eb'] in newset:
                ev.append(dict(bar_time=_t(t['entry_time']), system=nm, event='BOUGHT', price=_fmt(t['entry'], 5),
                               stop=_fmt(t['initial_stop'], 5), detail=f"size x{t['size_mult']:.2f}, {t['units']:.4g} units"))
            if t['xb'] in newset:
                ev.append(dict(bar_time=_t(t['exit_time']), system=nm, event='SOLD', price=_fmt(t['exit'], 5),
                               detail=f"{t['reason']}, P&L ${t['pnl']:.2f} ({t['R']:+.2f}R)"))
        op = o['open']
        if op is not None and op['eb'] in newset:
            ev.append(dict(bar_time=_t(op['entry_time']), system=nm, event='BOUGHT', price=_fmt(op['entry'], 5),
                           stop=_fmt(op['initial_stop'], 5), detail=f"size x{op['size_mult']:.2f}, {op['units']:.4g} units"))
    for e in ev:
        e.update(logged_at_utc=stamp, market=sym)
    ev.sort(key=lambda e: (e['bar_time'], e['system']))
    # closed trades: append new ones, and check old ones still come out the same
    tpath = os.path.join(root, 'logs', 'trades.csv')
    logged = pd.read_csv(tpath) if os.path.exists(tpath) else pd.DataFrame(columns=TRADE_COLS)
    logged = logged[logged.market == sym]
    keyed = {(r.system, r.entry_time): r for r in logged.itertuples()}
    new_trades, seen = [], set()
    for nm, o in out.items():
        for t in o['trades']:
            k = (nm, _t(t['entry_time'])); seen.add(k)
            row = dict(logged_at_utc=stamp, market=sym, system=nm, entry_time=k[1], entry=_fmt(t['entry'], 5),
                       initial_stop=_fmt(t['initial_stop'], 5), size_mult=_fmt(t['size_mult'], 3),
                       units=_fmt(t['units'], 6), exit_time=_t(t['exit_time']), exit=_fmt(t['exit'], 5),
                       reason=t['reason'], cost=_fmt(t['cost']), swap=_fmt(t['swap']), pnl=_fmt(t['pnl']), R=_fmt(t['R'], 3))
            if k not in keyed:
                new_trades.append(row)
            else:
                old = keyed[k]
                if old.exit_time != row['exit_time'] or abs(float(old.pnl) - row['pnl']) > 0.05:
                    ev.append(dict(logged_at_utc=stamp, market=sym, bar_time=k[1], system=nm, event='MISMATCH',
                                   detail=f"logged exit {old.exit_time} P&L {old.pnl}, now {row['exit_time']} P&L {row['pnl']}"))
    for k in keyed:
        if k not in seen:
            ev.append(dict(logged_at_utc=stamp, market=sym, bar_time=k[1], system=k[0], event='MISMATCH',
                           detail='a logged trade no longer appears when the rules are replayed'))
    if any(e['event'] == 'MISMATCH' for e in ev):
        state.setdefault('mismatches', 0)
        state['mismatches'] += sum(e['event'] == 'MISMATCH' for e in ev)
    _append(os.path.join(root, 'logs', 'bars.csv'), BAR_COLS, bar_rows)
    _append(os.path.join(root, 'logs', 'events.csv'), EVENT_COLS, ev)
    _append(tpath, TRADE_COLS, new_trades)
    if len(idx):
        state['last_bar'][sym] = str(idx[-1])
    res.update(out=out, eq=eq, h4=h4, risk_total=risk_total, new_bars=len(new), new_events=len(ev))
    return res


def write_status(root, results, cfg, state, stamp):
    L = ["# v2 forward test: status", "",
         f"Updated {stamp} UTC. Paper trading only: no orders go to any broker. Times are broker time (New York + 7h).", ""]
    for r in results:
        L.append(f"## {r['name']}")
        L.append("")
        if r.get('fetch_error'):
            L += [f"- **Price update failed on this run:** {r['fetch_error']}. Shown below is the last good data.", ""]
        if r.get('note') or 'out' not in r:
            L += [f"- {r.get('note', 'no data')}", ""]
            continue
        eq, h4, out = r['eq'], r['h4'], r['out']
        closed = [t for o in out.values() for t in o['trades']]
        realized = sum(t['pnl'] for t in closed)
        L += [f"- **Last completed bar:** {_t(r['last_bar'])}, close {h4.close.iloc[-1]:.5g}",
              f"- **Equity:** ${cfg['account_size'] + eq.iloc[-1]:,.2f} (started ${cfg['account_size']:,.0f} on {_t(r['start'])}), "
              f"{len(closed)} closed trades, realized ${realized:,.2f}", ""]
        rows = []
        for nm, o in out.items():
            op = o['open']
            if op is not None:
                rows.append(f"| {nm} | in a trade since {_t(op['entry_time'])} at {op['entry']:.5g} | "
                            f"**sell stop {op['stop']:.5g}** | open P&L ${op['unrealized']:,.2f} |")
            elif o['sig'][-1] == 1:
                rows.append(f"| {nm} | **buy at next bar's open** | stop {o['sl'][-1]:.5g} below the fill | size x{o['rm'][-1]:.2f} |")
            else:
                rows.append(f"| {nm} | flat | | |")
        L += ["| System | Position | Stop | |", "|---|---|---|---|"] + rows + [""]
    if state.get('mismatches'):
        L += [f"**Warning:** {state['mismatches']} mismatch(es) between logged and replayed trades. See logs/events.csv.", ""]
    with open(os.path.join(root, 'STATUS.md'), 'w') as f:
        f.write("\n".join(L))


def main(argv=None, root=ROOT, source_factory=None, now=None, log=print):
    ap = argparse.ArgumentParser()
    ap.add_argument('--now', help='pretend the time is this (UTC), for testing')
    a = ap.parse_args(argv)
    now = now or (pd.Timestamp(a.now, tz='UTC').to_pydatetime() if a.now else dt.datetime.now(dt.timezone.utc))
    stamp = now.strftime('%Y-%m-%d %H:%M')
    cfg = load_cfg(root)
    spath = os.path.join(root, 'state', 'state.json')
    state = json.load(open(spath)) if os.path.exists(spath) else {'start': {}, 'last_bar': {}}
    for d in ('data', 'logs', 'state', 'reports'):   # the save step on GitHub needs every one of these to exist
        os.makedirs(os.path.join(root, d), exist_ok=True)
    if source_factory is None:
        kind = cfg.get('price_source', 'oanda_then_dukascopy')
        if kind == 'oanda_then_dukascopy':
            source_factory = lambda sym: FallbackSource(sym, os.path.join(root, 'data'), cfg['bootstrap_months'], log,
                                                        switch_after_hours=cfg.get('switch_after_hours', 72))
        else:
            Src = DukascopySource if kind == 'dukascopy' else OandaGithubSource
            source_factory = lambda sym: Src(sym, os.path.join(root, 'data'), cfg['bootstrap_months'], log)
    results = []
    for sym, mkt in cfg['markets'].items():
        if not mkt.get('enabled', True):
            continue
        try:
            results.append(process_market(sym, mkt, cfg, state, source_factory(sym), now, root, stamp, log))
        except Exception as e:   # one market failing must not stop the others
            log(f"{sym}: ERROR {e!r}")
            results.append(dict(sym=sym, name=mkt.get('name', sym), note=f"error on this run: {e!r}", error=True))
    write_status(root, results, cfg, state, stamp)
    from .report import maybe_weekly
    rep = maybe_weekly(root, results, cfg, state, now, log)
    state['last_run_utc'] = stamp
    os.makedirs(os.path.dirname(spath), exist_ok=True)
    json.dump(state, open(spath, 'w'), indent=1, default=str)
    gh = os.environ.get('GITHUB_OUTPUT')
    if gh and rep and cfg.get('weekly_issue', True):
        with open(gh, 'a') as f:
            f.write(f"report={os.path.relpath(rep, root)}\n")
    for r in results:
        log(f"{r['sym']}: " + (r.get('note') or f"last bar {_t(r['last_bar'])}, {r.get('new_bars', 0)} new bars, {r.get('new_events', 0)} events"))
    for r in results:
        if r.get('fetch_error'):
            log(f"{r['sym']}: FAILED: {r['fetch_error']}")
    if any(r.get('error') for r in results):
        sys.exit(1)   # makes the run show red on GitHub, which emails you
    return results


if __name__ == '__main__':
    main()
