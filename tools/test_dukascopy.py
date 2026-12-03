"""Offline test of the Dukascopy fetcher: serves made-up .bi5 files (month hour candles, day minute candles, hourly
ticks) in Dukascopy's binary format and checks the cache ends up holding exactly the hourly bars they encode,
including hours that are published late. Run: python tools/test_dukascopy.py"""
import datetime as dt, lzma, os, struct, sys, tempfile
import numpy as np, pandas as pd
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fwd import dukascopy as D

UTC = dt.timezone.utc
rng = np.random.default_rng(1)
hours = pd.date_range('2024-09-01', '2026-12-04', freq='h', tz='UTC', inclusive='left')
hours = hours[~((hours.weekday == 5) | ((hours.weekday == 6) & (hours.hour < 22)) | ((hours.weekday == 4) & (hours.hour >= 21)))]
px = np.round(3000 + np.cumsum(rng.normal(0, 3, len(hours))), 3)
TRUE = pd.DataFrame({'open': px, 'high': px + 2.5, 'low': px - 1.75, 'close': px + 0.5}, index=hours)
NOW = [None]
LATE = {pd.Timestamp('2026-12-03 15:00', tz='UTC')}   # this hour's file appears 70 minutes late
CALLS = []

def lz(b): return lzma.compress(b, format=lzma.FORMAT_ALONE)
def i3(x): return int(round(x * 1000))

def fake_get(url):
    CALLS.append(url)
    parts = url.split('/datafeed/XAUUSD/')[1].split('/')
    y, m = int(parts[0]), int(parts[1]) + 1
    now = NOW[0]
    if parts[-1] == 'BID_candles_hour_1.bi5':
        base = pd.Timestamp(dt.datetime(y, m, 1, tzinfo=UTC)); end = base + pd.offsets.MonthBegin(1)
        if end > now: return None
        rows = []
        for t in pd.date_range(base, end, freq='h', inclusive='left'):   # flat candles with 0 volume when closed
            if t in TRUE.index:
                r = TRUE.loc[t]; rows.append(struct.pack('>5i1f', int((t - base).total_seconds()), i3(r.open), i3(r.close), i3(r.low), i3(r.high), 5.0))
            else:
                rows.append(struct.pack('>5i1f', int((t - base).total_seconds()), 1, 1, 1, 1, 0.0))
        return lz(b''.join(rows))
    d = int(parts[2])
    if parts[-1] == 'BID_candles_min_1.bi5':
        base = pd.Timestamp(dt.datetime(y, m, d, tzinfo=UTC))
        if base + pd.Timedelta(days=1) > now: return None
        rows = []
        for t in TRUE.index[(TRUE.index >= base) & (TRUE.index < base + pd.Timedelta(days=1))]:
            r = TRUE.loc[t]; s0 = int((t - base).total_seconds())
            for k, (o, h, l, c) in enumerate([(r.open, r.open, r.open, r.open), (r.open, r.high, r.open, r.high), (r.high, r.high, r.low, r.low), (r.low, r.low, r.low, r.close)]):
                rows.append(struct.pack('>5i1f', s0 + 60 * k, i3(o), i3(c), i3(l), i3(h), 1.0))
        return lz(b''.join(rows))
    h = int(parts[3][:2]); t = pd.Timestamp(dt.datetime(y, m, d, h, tzinfo=UTC))
    avail = t + pd.Timedelta(hours=1) + (pd.Timedelta(minutes=70) if t in LATE else pd.Timedelta(minutes=5))
    if t not in TRUE.index or now < avail: return None
    r = TRUE.loc[t]
    return lz(b''.join(struct.pack('>3i2f', ms, i3(p) + 300, i3(p), 1.0, 1.0) for ms, p in [(10, r.open), (900, r.high), (2000, r.low), (3000, r.close)]))

D._get = fake_get
tmp = tempfile.mkdtemp()
src = D.DukascopySource('XAUUSD', tmp, bootstrap_months=24, log=lambda *a: None)
checks = []
A, B = (sys.argv[1:3] if len(sys.argv) > 2 else ('2026-12-02 20:20', '2026-12-03 23:20'))
for now in pd.date_range(A, B, freq='h', tz='UTC'):
    NOW[0] = now
    src.update(now.to_pydatetime())
    th = src.through()
    got = pd.read_csv(src.csv, index_col=0); got.index = pd.to_datetime(got.index, utc=True)
    want = TRUE[(TRUE.index >= got.index[0].replace(day=1, hour=0)) & (TRUE.index < th)]
    ok = got.index.equals(want.index) and np.allclose(got[['open', 'high', 'low', 'close']].values, want.values, atol=1e-9)
    checks.append(ok)
    print(f"now {now:%m-%d %H:%M}  final through {th:%m-%d %H:%M}  bars {len(got)}  match {ok}  requests {len(CALLS)}")
    CALLS.clear()
assert all(checks), 'cache does not match the source'
h1, through = src.h1()
print('broker-time bars end', h1.index[-1], 'final through', through)
print('ALL OK')
