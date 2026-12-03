"""Replay check: run the live tester hour by hour over recent months as if it had been switched on at START,
then compare everything it logged with one backtest over the same bars using the ORIGINAL v2 code
(v2/code/engine2.py + strat2.py, as used in v4).

The tester sees only the hours that had ended at each simulated run and only `bootstrap_months` of history,
exactly as it will live; about 10% of runs are skipped at random to prove a missed run changes nothing.
Usage: python tools/replay_check.py <dir with OANDA H1 pickles> <dir with original v2 code> <output dir>
"""
import datetime as dt
import json
import os
import shutil
import sys

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
from fwd import run as RUN, strategy as S
from fwd.dukascopy import to_broker

DATA, ORIG, OUT = sys.argv[1], sys.argv[2], sys.argv[3]
sys.path.insert(0, ORIG)
import engine2 as E2, strat2   # noqa: E402

START = pd.Timestamp('2026-06-01')            # broker time, a Monday
END_UTC = pd.Timestamp('2026-12-03 00:30', tz='UTC')
FIRST_UTC = pd.Timestamp('2026-05-31 21:30', tz='UTC')


class FrameSource:
    """Stands in for the price source: serves only the hours that had ended at `now`."""
    def __init__(self, h1, months):
        self.full, self.months = h1, months

    def update(self, now):
        self.now_b = to_broker(pd.DatetimeIndex([pd.Timestamp(now)]))[0]

    def through(self):
        return self.now_b.floor('h')

    def h1(self):
        through = self.now_b.floor('h')
        lo = through - pd.DateOffset(months=self.months)
        df = self.full[(self.full.index >= lo) & (self.full.index + pd.Timedelta(hours=1) <= through)]
        return df, through


def main():
    root = os.path.join(OUT, 'sandbox')
    shutil.rmtree(root, ignore_errors=True)
    os.makedirs(root)
    cfg_txt = open(os.path.join(HERE, 'config.toml')).read().replace('start = "auto"', f'start = "{START:%Y-%m-%d}"')
    open(os.path.join(root, 'config.toml'), 'w').write(cfg_txt)
    shutil.copy(os.path.join(HERE, 'reference.json'), root)
    cfg = RUN.load_cfg(root)
    full = {s: pd.read_pickle(os.path.join(DATA, f'{s}_oanda_h1.pkl')) for s in cfg['markets']}
    rng = np.random.default_rng(7)
    runs, skipped = 0, 0
    t = FIRST_UTC
    quiet = lambda *a: None
    while t <= END_UTC:
        if t.weekday() == 5 and t.hour != 12:
            t += pd.Timedelta(hours=1); continue
        if rng.random() < 0.10 and t < END_UTC - pd.Timedelta(hours=2):
            skipped += 1
        else:
            RUN.main([], root=root, now=t.to_pydatetime(), log=quiet,
                     source_factory=lambda s: FrameSource(full[s], cfg['bootstrap_months']))
            runs += 1
        t += pd.Timedelta(hours=1)
    # ---- one backtest over the same bars with the original code
    agg = RUN.AGG
    last_b = to_broker(pd.DatetimeIndex([END_UTC]))[0].floor('h')
    lines = [f"# Replay check, {START:%b %d} to {last_b:%b %d, %Y} (broker time)", "",
             f"{runs} simulated hourly runs, {skipped} skipped at random. History given to the tester: "
             f"{cfg['bootstrap_months']} months. Backtest: original v2 engine2.py + strat2.py on all OANDA history since 2006.", ""]
    logged_tr = pd.read_csv(os.path.join(root, 'logs', 'trades.csv'))
    bars_log = pd.read_csv(os.path.join(root, 'logs', 'bars.csv'))
    summary = {}
    for sym, mkt in cfg['markets'].items():
        h1 = full[sym][full[sym].index + pd.Timedelta(hours=1) <= last_b]
        h4, d1 = RUN.bars(h1, last_b)
        m = h4.index >= START
        df = h4[m]
        cost = S.cost_per_unit(h4, mkt)
        fl = np.full(len(h4), mkt['swap_long_pct_per_year'] / 100)
        bt_trades, n_sig, sig_bad, pos_bad = [], 0, [], []
        lb = bars_log[bars_log.market == sym].set_index('bar_time')
        for n_in, n_out in S.SYSTEMS:
            nm = S.sys_name(n_in, n_out)
            sp = strat2.build(h4, d1, n_in=n_in, n_out=n_out, sl_atr=3.0, trail_atr=4.0, sizing='trend', size_cap=1.5)
            sp.update(cost=cost, fin_long=fl, fin_short=fl)
            sp = {k: (np.asarray(v)[m] if isinstance(v, (np.ndarray, pd.Series, list)) else v) for k, v in sp.items()}
            t2, _ = E2.run(df, **sp, risk=25.0)
            lt_keys = set(zip(logged_tr[logged_tr.market == sym].system, logged_tr[logged_tr.market == sym].entry_time))
            inpos = np.zeros(len(df), dtype=int)
            for r in t2.itertuples():
                et = r.entry_time.strftime('%Y-%m-%d %H:%M')
                # the backtest closes a still-open trade on the last bar; live keeps it open
                forced = int(r.xb) == len(df) - 1 and (nm, et) not in lt_keys
                inpos[int(r.eb):int(r.xb) + (1 if forced else 0)] = 1
                bt_trades.append(dict(system=nm, entry_time=et, exit_time=r.exit_time.strftime('%Y-%m-%d %H:%M'),
                                      entry=r.entry, exit=r.exit, pnl=r.pnl, forced=forced))
            for i, ts in enumerate(df.index.strftime('%Y-%m-%d %H:%M')):
                n_sig += 1
                if ts not in lb.index:
                    sig_bad.append(f"{ts}: bar never logged"); continue
                row = lb.loc[ts]
                if int(row[f'{nm}_signal']) != int(sp['sig'][i]):
                    sig_bad.append(f"{ts} {nm}: logged signal {row[f'{nm}_signal']}, backtest {sp['sig'][i]}")
                if int(row[f'{nm}_in_trade']) != inpos[i]:
                    pos_bad.append(f"{ts} {nm}: logged in-trade {row[f'{nm}_in_trade']}, backtest {inpos[i]}")
        bt = pd.DataFrame(bt_trades)
        # drop the backtest's forced close of positions still open at the end
        lt = logged_tr[logged_tr.market == sym]
        keys_l = {(r.system, r.entry_time): r for r in lt.itertuples()}
        keys_b = {(r.system, r.entry_time): r for r in bt.itertuples()}
        open_at_end = [k for k, r in keys_b.items() if r.forced]
        matched, diff = 0, []
        for k, r in keys_b.items():
            if k in open_at_end:
                continue
            if k not in keys_l:
                diff.append(f"{k}: in backtest, not logged"); continue
            l = keys_l[k]
            if l.exit_time != r.exit_time or abs(l.pnl - r.pnl) > 0.01 or abs(l.entry - r.entry) > 1e-6:
                diff.append(f"{k}: logged exit {l.exit_time} P&L {l.pnl}, backtest {r.exit_time} P&L {r.pnl:.2f}")
            else:
                matched += 1
        diff += [f"{k}: logged, not in backtest" for k in keys_l if k not in keys_b]
        pnl_l, pnl_b = lt.pnl.sum(), bt[~bt.apply(lambda r: (r.system, r.entry_time) in open_at_end, axis=1)].pnl.sum()
        summary[sym] = dict(bars=int(m.sum()), decisions=n_sig, signal_diffs=len(sig_bad), position_diffs=len(pos_bad),
                            trades_matched=matched, trade_diffs=len(diff), open_at_end=len(open_at_end),
                            logged_pnl=round(pnl_l, 2), backtest_pnl=round(pnl_b, 2))
        lines += [f"## {cfg['markets'][sym]['name']}", "",
                  f"- {int(m.sum())} H4 bars x 4 systems = {n_sig} bar decisions: {len(sig_bad)} signal differences, "
                  f"{len(pos_bad)} in-trade differences",
                  f"- Closed trades: {matched} match the backtest exactly (entry, exit time, P&L to the cent), {len(diff)} differ; "
                  f"{len(open_at_end)} still open at the end",
                  f"- Closed-trade P&L: logged ${pnl_l:,.2f}, backtest ${pnl_b:,.2f}", ""]
        lines += [f"  - {x}" for x in (sig_bad + pos_bad + diff)[:20]]
    reps = sorted(os.listdir(os.path.join(root, 'reports'))) if os.path.isdir(os.path.join(root, 'reports')) else []
    ev = pd.read_csv(os.path.join(root, 'logs', 'events.csv'))
    lines += [f"Weekly reports written during the replay: {len(reps)}. MISMATCH events: {int((ev.event == 'MISMATCH').sum())}.", ""]
    open(os.path.join(OUT, 'replay_check.md'), 'w').write("\n".join(lines))
    json.dump(summary, open(os.path.join(OUT, 'replay_check.json'), 'w'), indent=1)
    print("\n".join(lines))


if __name__ == '__main__':
    main()
