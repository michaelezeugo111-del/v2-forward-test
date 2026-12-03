"""Builds reference.json: what the v2 ensemble did per week in the backtest (OANDA prices, 2007 to Dec 2, 2026),
with the same cost model as config.toml and the historical swap rates used in v2/v4. Needs the OANDA H1 bars that
v4/code/fetch.py builds (path in the first argument)."""
import json, os, sys
import numpy as np, pandas as pd
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fwd import strategy as S
from fwd.run import load_cfg

FF = {2004: 1.35, 2005: 3.2, 2006: 5.0, 2007: 5.0, 2008: 1.9, 2009: .16, 2010: .18, 2011: .1, 2012: .14, 2013: .11, 2014: .09,
      2015: .13, 2016: .4, 2017: 1.0, 2018: 1.83, 2019: 2.16, 2020: .38, 2021: .08, 2022: 1.68, 2023: 5.02, 2024: 5.14, 2025: 4.2, 2026: 3.6}
JPY = {2003: 0, 2004: 0, 2005: 0, 2006: .2, 2007: .5, 2008: .4, 2009: .1, 2010: .1, 2011: .1, 2012: .1, 2013: .1, 2014: .1, 2015: .1,
       2016: 0, 2017: 0, 2018: 0, 2019: 0, 2020: 0, 2021: 0, 2022: 0, 2023: 0, 2024: .1, 2025: .5, 2026: .75}
AGG = {'open': 'first', 'high': 'max', 'low': 'min', 'close': 'last', 'volume': 'sum'}


def hist_swap(sym, idx):
    y = np.clip(idx.year, 2004, 2026)
    usd = np.array([FF[v] for v in y]) / 100
    if sym == 'XAUUSD':
        return usd + 0.04
    if sym == 'XAGUSD':
        return usd + 0.025
    return np.array([JPY[v] for v in y]) / 100 - usd + 0.01


def reference(sym, h1, mkt, start='2007-01-01', end=None):
    h4 = h1.resample('4h').agg(AGG).dropna(); d1 = h1.resample('1D').agg(AGG).dropna()
    if end:
        h4 = h4[h4.index < end]
    out, eq = S.run_market(h4, d1, mkt, start, 100.0, close_at_end=True, finl=hist_swap(sym, h4.index))
    tr = [t for o in out.values() for t in o['trades']]
    pnl = np.array([t['pnl'] for t in tr])
    wk = eq.groupby((eq.index + pd.Timedelta(days=2)).to_period('W-SUN')).last().diff().dropna()
    d = (eq + 10000).resample('D').last().dropna(); d = d[d.index.dayofweek < 5]; r = d.diff().dropna() / 10000
    years = (eq.index[-1] - eq.index[0]).days / 365.25
    return dict(period=f"{eq.index[0]:%Y}-{eq.index[-1]:%b %Y}", weeks=len(wk), weekly_mean=round(wk.mean(), 2),
                weekly_std=round(wk.std(), 2), trades_per_week=round(len(pnl) / (years * 52.18), 3),
                win_rate=round(100 * (pnl > 0).mean(), 1), avg_R=round(pnl.mean() / 25.0, 3),
                PF=round(pnl[pnl > 0].sum() / -pnl[pnl <= 0].sum(), 2), sharpe=round(np.sqrt(252) * r.mean() / r.std(), 2),
                net_return_pct=round(pnl.sum() / 100, 1), trades=len(pnl))


if __name__ == '__main__':
    data = sys.argv[1]
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cfg = load_cfg(root)
    ref = {}
    for sym, mkt in cfg['markets'].items():
        h1 = pd.read_pickle(os.path.join(data, f'{sym}_oanda_h1.pkl'))
        ref[sym] = reference(sym, h1, mkt, start='2008-01-01' if sym == 'XAGUSD' else '2007-01-01')
        print(sym, ref[sym])
    json.dump(ref, open(os.path.join(root, 'reference.json'), 'w'), indent=1)
