"""The v2 ensemble rules and the backtest engine, copied from v2/code/strat2.py and v2/code/engine2.py.

The rules are the v2 ensemble exactly as backtested in v2 and v4: H4 bars, long only, four Donchian systems
(20/10, 40/20, 55/20, 15/15) at a quarter of the risk each, 3 x ATR(20) initial stop, 4 x ATR(20) chandelier trail,
close above the 600-bar SMA required, size scaled by gold's 126-day trend strength (clamped 0.25 to 1.5).

Changes from the backtest code, none of which alter a decision:
- only the features v2 uses are kept (no pyramiding, partial exits, shorts), and numba is not needed;
- a trade still open on the last bar is NOT closed there (the backtest closed it to score it; live it stays open);
- the engine also returns, for every bar, whether each system is in a trade and where its stop sits, the reason
  for each exit, the cost and swap charged, and the open position at the end.
tools/replay_check.py proves the outputs equal the original engine2.py + strat2.py on the same bars.
"""
import numpy as np
import pandas as pd

SYSTEMS = [(20, 10), (40, 20), (55, 20), (15, 15)]   # (entry channel, exit channel)
SL_ATR, TRAIL_ATR, ATR_N, SMA_N, SIZE_CAP = 3.0, 4.0, 20, 600, 1.5


def sys_name(n_in, n_out):
    return f"D{n_in}/{n_out}"


def atr(df, n=14):
    pc = df.close.shift(1)
    tr = pd.concat([df.high - df.low, (df.high - pc).abs(), (df.low - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False).mean()


def d1_to_h4(h4, s):
    """Map a daily series to H4 bars using the previous completed day's value (no lookahead)."""
    s = s.shift(1)
    idx = h4.index.normalize()
    return pd.Series(s.reindex(idx, method='ffill').values, index=h4.index)


def build(h4, d1, n_in, n_out):
    """Per-bar inputs for one system (same maths as strat2.build with the v2 ensemble settings)."""
    a = atr(h4, ATR_N)
    c = h4.close
    up = c > h4.high.rolling(n_in).max().shift(1)
    longok = (c > c.rolling(SMA_N).mean()).fillna(False)
    sig = np.where(up & longok, 1, 0)
    xl = c < h4.low.rolling(n_out).min().shift(1)
    r = d1_to_h4(h4, d1.close / d1.close.shift(126) - 1)
    z = r / d1_to_h4(h4, (d1.close.pct_change().rolling(126).std() * np.sqrt(126)))
    rm = np.clip((0.5 + 0.5 * z).fillna(1).values, 0.25, SIZE_CAP)
    return dict(sig=sig, sl=SL_ATR * a.values, rm=rm, trail=TRAIL_ATR * a.values, exit_long=xl.values)


def day_index(idx):
    return ((idx.normalize() - pd.Timestamp('2000-01-01')).days).values.astype(np.int64)


def simulate(o, h, l, c, day, sig, sl_d, rm, trail_d, exl, cost, finl, risk, close_at_end=False):
    """Long-only copy of engine2._sim. Signals at bar p act at the open of bar p+1; the stop is checked first
    (a gap below it fills at the open); a close below the exit channel exits at that close; the trail is raised
    after the bar. cost = round trip $ per unit, charged once per trade; finl = yearly swap rate on entry value,
    charged per calendar night held."""
    n = len(o)
    nan = np.nan
    eq = np.zeros(n)
    in_pos = np.zeros(n, dtype=bool)
    stop_path = np.full(n, nan)
    trades = []
    realized = 0.0
    pos = 0
    units = avg = stop = r0 = risk0 = hi = costpu = fin_acc = rm0 = 0.0
    ebar = 0
    for i in range(1, n):
        p = i - 1
        if pos != 0 and day[i] > day[p]:
            fin_acc += units * avg * finl[i] * (day[i] - day[p]) / 365.0
        if pos == 0 and sig[p] != 0 and sl_d[p] > 0 and rm[p] > 0:
            pos = 1; avg = o[i]; r0 = sl_d[p]; rm0 = rm[p]
            risk0 = risk * rm[p]; units = risk0 / r0
            stop = avg - r0
            ebar = i; hi = h[i]; costpu = cost[p]; fin_acc = 0.0
        if pos != 0:
            exit_px = nan; why = ''
            if ebar < i and o[i] <= stop:
                exit_px = o[i]; why = 'stop (gap)'
            elif l[i] <= stop:
                exit_px = stop; why = 'stop'
            if exit_px != exit_px:
                if exl[i]:
                    exit_px = c[i]; why = 'exit channel'
                elif close_at_end and i == n - 1:
                    exit_px = c[i]; why = 'end of data'
            if exit_px == exit_px:
                pnl = units * ((exit_px - avg) - costpu) - fin_acc
                realized += pnl
                trades.append(dict(eb=ebar, xb=i, entry=avg, initial_stop=avg - r0, size_mult=rm0, units=units,
                                   exit=exit_px, reason=why, cost=units * costpu, swap=fin_acc, pnl=pnl, R=pnl / risk))
                pos = 0; units = 0.0
            else:
                hi = max(hi, h[i])
                if trail_d[i] > 0:
                    stop = max(stop, hi - trail_d[i])
        unreal = 0.0
        if pos != 0:
            unreal = units * ((c[i] - avg) - costpu) - fin_acc
            in_pos[i] = True
            stop_path[i] = stop
        eq[i] = realized + unreal
    open_pos = None
    if pos != 0:
        open_pos = dict(eb=ebar, entry=avg, initial_stop=avg - r0, size_mult=rm0, units=units, stop=stop,
                        swap=fin_acc, cost=units * costpu, unrealized=eq[n - 1] - realized)
    return trades, eq, in_pos, stop_path, open_pos


def cost_per_unit(h4, mkt):
    """Round-trip cost in price units per unit traded (spread + slippage + commission)."""
    if mkt.get('cost_model') == 'v2_gold':
        return 0.40 + 0.0001 * h4.close.values
    return mkt['cost_bp_roundtrip'] * 1e-4 * h4.close.values


def run_market(h4, d1, mkt, start, risk_total=100.0, close_at_end=False, finl=None):
    """Run the four systems on bars from `start` (indicators use all history before it, as the backtest did).
    Returns per-system results and the combined equity curve (P&L in account $ on a $10,000-style account)."""
    m = h4.index >= pd.Timestamp(start)
    df = h4[m]
    idx = df.index
    if finl is None:
        finl = np.full(len(h4), mkt['swap_long_pct_per_year'] / 100.0)
    cost = cost_per_unit(h4, mkt)
    day = day_index(idx)
    out = {}
    eq_total = np.zeros(len(df))
    for n_in, n_out in SYSTEMS:
        s = build(h4, d1, n_in, n_out)
        risk = risk_total / len(SYSTEMS)
        tr, eq, inp, stp, op = simulate(df.open.values, df.high.values, df.low.values, df.close.values, day,
                                        s['sig'][m], s['sl'][m], s['rm'][m], s['trail'][m],
                                        np.asarray(s['exit_long'][m], dtype=bool), cost[m], np.asarray(finl)[m],
                                        risk, close_at_end)
        for t in tr:
            t['entry_time'] = idx[t['eb']]; t['exit_time'] = idx[t['xb']]
        if op is not None:
            op['entry_time'] = idx[op['eb']]
        out[sys_name(n_in, n_out)] = dict(trades=tr, eq=eq, in_pos=inp, stop=stp, open=op,
                                          sig=s['sig'][m], sl=s['sl'][m], rm=s['rm'][m], risk=risk)
        eq_total += eq
    return out, pd.Series(eq_total, index=idx)
