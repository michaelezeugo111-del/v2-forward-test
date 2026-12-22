"""Offline test of fwd/fallback.py (OANDA first, Dukascopy after OANDA's data stops). No network: OANDA's cache,
the GitHub copy of Dukascopy and Dukascopy's own feed are all made up here. Run: python tools/test_fallback.py

Checks:
 1. while OANDA keeps up, nothing switches and the bars are OANDA's;
 2. once OANDA is more than 72 trading hours behind, the market switches at OANDA's last complete hour, measures the
    OANDA - Dukascopy price gap on the hours before, and the bars after the switch are Dukascopy's plus that gap;
 3. the GitHub copy fills whole days and Dukascopy's own feed the hours after it, hour by hour as runs go on;
 4. with the GitHub copy gone, Dukascopy's own feed alone fills everything since the switch (built-in gap);
 5. with Dukascopy's own feed refusing (as from this workspace), the GitHub copy alone is used and the run goes on;
 6. with every source stopped, the run fails once prices are more than 96 trading hours old;
 7. a Dukascopy answer on the wrong price scale is thrown away;
 8. bars before the switch never change, and OANDA coming back later doesn't change bars after it.
"""
import datetime as dt, gzip, io, json, lzma, os, struct, sys, tempfile
import numpy as np, pandas as pd
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fwd import dukascopy as D, fallback as F, oanda_github as O

UTC = dt.timezone.utc
GAP = 0.25                                  # OANDA mid - Dukascopy bid, made up
rng = np.random.default_rng(7)
hours = pd.date_range('2026-06-01', '2026-12-23', freq='h', tz='UTC', inclusive='left')
hours = hours[~((hours.weekday == 5) | ((hours.weekday == 6) & (hours.hour < 22)) | ((hours.weekday == 4) & (hours.hour >= 21)))]
px = np.round(3600 + np.cumsum(rng.normal(0, 3, len(hours))), 3)
DUKA = pd.DataFrame({'open': px, 'high': px + 2.5, 'low': px - 1.75, 'close': px + 0.5}, index=hours)
OANDA = DUKA + GAP + rng.normal(0, 0.02, DUKA.shape).round(3)
OANDA_STOPS = pd.Timestamp('2026-12-11 18:00', tz='UTC')
STATE = dict(now=None, mirror=True, direct=True, scale=1000.0, oanda_until=OANDA_STOPS, calls=[])


def i3(x, s): return int(round(x * s))
def lz(b): return lzma.compress(b, format=lzma.FORMAT_ALONE)


def fake_direct(url):
    """Dukascopy's own feed: day files once the day is over, hour tick files 5 minutes after the hour."""
    STATE['calls'].append(url)
    if not STATE['direct']:
        raise OSError('503 Service Unavailable')
    s = STATE['scale']; now = STATE['now']
    parts = url.split('/datafeed/XAUUSD/')[1].split('/')
    y, m, d = int(parts[0]), int(parts[1]) + 1, int(parts[2])
    if parts[-1] == 'BID_candles_min_1.bi5':
        base = pd.Timestamp(dt.datetime(y, m, d, tzinfo=UTC))
        if base + pd.Timedelta(days=1) > now: return None
        rows = []
        for t in DUKA.index[(DUKA.index >= base) & (DUKA.index < base + pd.Timedelta(days=1))]:
            r = DUKA.loc[t]; s0 = int((t - base).total_seconds())
            for k, (o, h, l, c) in enumerate([(r.open, r.open, r.open, r.open), (r.open, r.high, r.open, r.high), (r.high, r.high, r.low, r.low), (r.low, r.low, r.low, r.close)]):
                rows.append(struct.pack('>5i1f', s0 + 60 * k, i3(o, s), i3(c, s), i3(l, s), i3(h, s), 1.0))
        return lz(b''.join(rows))
    h = int(parts[3][:2]); t = pd.Timestamp(dt.datetime(y, m, d, h, tzinfo=UTC))
    if t not in DUKA.index or now < t + pd.Timedelta(minutes=65): return None
    r = DUKA.loc[t]
    return lz(b''.join(struct.pack('>3i2f', ms, i3(p, s) + 300, i3(p, s), 1.0, 1.0) for ms, p in [(10, r.open), (900, r.high), (2000, r.low), (3000, r.close)]))


def fake_mirror(url):
    """The GitHub copy: whole UTC days, refreshed at 00:30, 06:30, 12:30 and 18:30 UTC (it lags up to 6 hours)."""
    STATE['calls'].append(url)
    if not STATE['mirror']:
        return None
    now = STATE['now']
    last_refresh = now.floor('6h') + pd.Timedelta(minutes=30)
    if last_refresh > now: last_refresh -= pd.Timedelta(hours=6)
    x = DUKA[DUKA.index < last_refresh.floor('D')]
    csv = 't,o,h,l,c\n' + ''.join(f"{int(t.timestamp())},{r.open},{r.high},{r.low},{r.close}\n" for t, r in x.iterrows())
    return gzip.compress(csv.encode())


def fake_oanda_update(self, now=None, check_stale=True):
    """OANDA's cache: hours up to min(oanda_until, now - 20 h) (its normal daily lag)."""
    now = pd.Timestamp(now)
    th = min(STATE['oanda_until'], (now - pd.Timedelta(hours=20)).floor('h'))
    x = OANDA[OANDA.index < th].assign(volume=1.0)
    os.makedirs(self.dir, exist_ok=True)
    x.to_csv(self.csv, float_format='%.5f', date_format='%Y-%m-%dT%H:%M:%SZ')
    json.dump({'final_through_utc': th.strftime('%Y-%m-%dT%H:%M:%SZ')}, open(self.meta, 'w'))
    return 0


D._get = fake_direct
F._get = fake_mirror
O.OandaGithubSource.update = fake_oanda_update
ok = []


def check(name, cond):
    ok.append(bool(cond)); print(('PASS ' if cond else 'FAIL ') + name)


def bars_utc(src):
    h1, th = src.h1()
    h1.index = h1.index - pd.Timedelta(hours=7)
    h1.index = h1.index.tz_localize('America/New_York', ambiguous='NaT').tz_convert('UTC')
    th = pd.Timestamp(th - pd.Timedelta(hours=7)).tz_localize('America/New_York').tz_convert('UTC')
    return h1[['open', 'high', 'low', 'close']], th


def run(src, t):
    STATE['now'] = pd.Timestamp(t, tz='UTC')
    return src.update(STATE['now'].to_pydatetime())


def expected(th, switch, gap=GAP):
    e = pd.concat([OANDA[OANDA.index < switch], DUKA[DUKA.index >= switch] + gap])
    return e[e.index < th]


quiet = lambda *a: None

# 1 + 2 + 3: OANDA keeps up until Dec 11 18:00, then stops; hourly runs Dec 10 to Dec 22
tmp = tempfile.mkdtemp()
src = F.FallbackSource('XAUUSD', tmp, log=quiet)
run(src, '2026-12-10 12:17')
check('1. no switch while OANDA keeps up', not os.path.exists(src.sw))
b, th = bars_utc(src)
check('1. bars are OANDA\'s', np.allclose(b.values, OANDA[OANDA.index < th].values, atol=1e-4))
switched_at = None
for t in pd.date_range('2026-12-10 13:17', '2026-12-22 01:17', freq='h'):
    run(src, t)
    if switched_at is None and os.path.exists(src.sw):
        switched_at = t
sw = json.load(open(src.sw))
check(f"2. switched once OANDA was over 72 trading hours behind (at {switched_at})",
      F.trading_hours_between(OANDA_STOPS, pd.Timestamp(switched_at, tz='UTC').floor('h')) == 73)
check('2. switch hour is OANDA\'s last complete hour', pd.Timestamp(sw['switch_utc']) == OANDA_STOPS)
check(f"2. measured price gap {sw['offset_added_to_dukascopy']} is close to {GAP}", abs(sw['offset_added_to_dukascopy'] - GAP) < 0.01)
b, th = bars_utc(src)
check(f"3. complete up to the last finished hour before the run ({th})", th == pd.Timestamp('2026-12-22 01:00', tz='UTC'))
e = expected(th, OANDA_STOPS)
check('3. bars = OANDA before the switch, Dukascopy + gap after', b.index.equals(e.index) and np.abs(b.values - e.values).max() < 0.011)
before = b[b.index < OANDA_STOPS].copy()

# 8: OANDA comes back with the missing days: nothing changes
STATE['oanda_until'] = pd.Timestamp('2026-12-23', tz='UTC')
run(src, '2026-12-22 02:17')
b2, th2 = bars_utc(src)
check('8. bars before the switch unchanged', b2[b2.index < OANDA_STOPS].equals(before))
check('8. OANDA coming back does not replace Dukascopy hours', np.abs(b2.loc[b.index].values - b.values).max() < 1e-9)
STATE['oanda_until'] = OANDA_STOPS

# 4: GitHub copy gone from the start: Dukascopy's own feed alone (needs a few runs: 60 files per run)
tmp = tempfile.mkdtemp(); STATE['mirror'] = False
src = F.FallbackSource('XAUUSD', tmp, log=quiet)
for t in pd.date_range('2026-12-21 20:17', '2026-12-22 01:17', freq='h'):
    run(src, t)
b, th = bars_utc(src)
g = json.load(open(src.sw))['offset_added_to_dukascopy']
check(f"4. without the GitHub copy the gap can't be measured, so the built-in one is used ({g})", g == F.DEFAULT_GAP['XAUUSD'])
e = expected(th, OANDA_STOPS, g)
check(f"4. without the GitHub copy, Dukascopy's feed alone catches up to {th}", th == pd.Timestamp('2026-12-22 01:00', tz='UTC') and b.index.equals(e.index) and np.abs(b.values - e.values).max() < 0.011)
STATE['mirror'] = True

# 5: Dukascopy's own feed refuses every request: the GitHub copy alone, run carries on
tmp = tempfile.mkdtemp(); STATE['direct'] = False
src = F.FallbackSource('XAUUSD', tmp, log=quiet)
n = run(src, '2026-12-22 08:17')
b, th = bars_utc(src)
e = expected(th, OANDA_STOPS)
check(f"5. with Dukascopy's feed refusing, the GitHub copy alone gives bars up to {th}", th == pd.Timestamp('2026-12-22 00:00', tz='UTC') and np.abs(b.values - e.values).max() < 0.011)

# 6: everything stopped: fails once more than 96 trading hours behind
STATE['mirror'] = False
try:
    run(src, '2026-12-25 12:17'); failed = False
except RuntimeError:
    failed = True
check('6. no failure at 60 trading hours behind', not failed)
try:
    run(src, '2026-12-27 23:17'); failed = False
except RuntimeError as ex:
    failed = 'trading hours behind' in str(ex)
check('6. fails once over 96 trading hours behind', failed)
STATE['mirror'] = True; STATE['direct'] = True

# 7: Dukascopy's feed answers on the wrong price scale: thrown away
tmp = tempfile.mkdtemp(); STATE['mirror'] = False; STATE['scale'] = 100.0
src = F.FallbackSource('XAUUSD', tmp, log=quiet)
run(src, '2026-12-14 12:17')
b, th = bars_utc(src)
check('7. wrong-scale prices ignored', th == OANDA_STOPS and b.index[-1] < OANDA_STOPS)
STATE['mirror'] = True; STATE['scale'] = 1000.0

print(f"\n{sum(ok)} of {len(ok)} checks passed")
sys.exit(0 if all(ok) else 1)
