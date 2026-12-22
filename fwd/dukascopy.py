"""Free price data from Dukascopy's public historical feed (no account, no key).

Bars are BID prices, the same feed the v2 forward test used. Files are fetched in the cheapest form available:
a whole month of hourly candles once the month is over, a day of minute candles once the day is over, and the
hourly tick file for hours of the current day. Hourly bars are cached in data/<SYMBOL>_h1.csv (UTC times) and only
new hours are fetched on each run. data/<SYMBOL>_meta.json records the hour up to which the cache is final.
"""
import datetime as dt
import json
import lzma
import os
import struct
import time
import urllib.error
import urllib.request

import pandas as pd

BASE = "https://datafeed.dukascopy.com/datafeed"
UA = "Mozilla/5.0 (compatible; v2-forward-tester/1.0)"
SCALE = {'XAUUSD': 1000.0, 'XAGUSD': 1000.0, 'USDJPY': 1000.0}
CANDLE = struct.Struct('>5i1f')   # seconds offset, open, close, low, high, volume
TICK = struct.Struct('>3i2f')     # ms offset, ask, bid, ask volume, bid volume
PUBLISH_GRACE = dt.timedelta(hours=2)   # an hour file still missing this long after the hour ends is treated as empty
UTC = dt.timezone.utc
# Whole-run time budget for downloads. GitHub stops the job at 20 minutes, so stop fetching well before that,
# save what was fetched, and let the next hourly run carry on from there.
RUN_START = time.monotonic()
FETCH_BUDGET_S = float(os.environ.get('FETCH_BUDGET_S', 600))


def _get(url, tries=4):
    """Bytes of the file, b'' for an empty file, None if the feed has no such file (404).
    Dukascopy limits how fast it serves files and answers 503 when asked too quickly, so wait longer after each
    refusal (5, 10, 20 s) before giving up."""
    for k in range(tries):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': UA})
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if k == tries - 1:
                raise
        except Exception:
            if k == tries - 1:
                raise
        time.sleep(min(5 * 2 ** k, 30))


def _decode(raw, rec):
    if not raw:
        return []
    data = lzma.decompress(raw)
    return [rec.unpack_from(data, i) for i in range(0, len(data) - rec.size + 1, rec.size)]


def _candles(raw, base, scale):
    rows = [(base + dt.timedelta(seconds=s), o / scale, h / scale, l / scale, c / scale, v)
            for s, o, c, l, h, v in _decode(raw, CANDLE) if v > 0]
    return pd.DataFrame(rows, columns=['time', 'open', 'high', 'low', 'close', 'volume']).set_index('time')


def _to_h1(df):
    if df.empty:
        return df
    return df.resample('1h').agg({'open': 'first', 'high': 'max', 'low': 'min', 'close': 'last', 'volume': 'sum'}).dropna()


def _ticks_h1(raw, base, scale):
    ticks = _decode(raw, TICK)
    if not ticks:
        return pd.DataFrame(columns=['open', 'high', 'low', 'close', 'volume'])
    bids = [b / scale for _, _, b, _, _ in ticks]
    return pd.DataFrame({'open': [bids[0]], 'high': [max(bids)], 'low': [min(bids)], 'close': [bids[-1]],
                         'volume': [float(len(bids))]}, index=pd.DatetimeIndex([base], name='time'))


def _url(sym, t, kind):
    m = t.month - 1   # the feed counts months from 0
    if kind == 'month':
        return f"{BASE}/{sym}/{t.year}/{m:02d}/BID_candles_hour_1.bi5"
    if kind == 'day':
        return f"{BASE}/{sym}/{t.year}/{m:02d}/{t.day:02d}/BID_candles_min_1.bi5"
    return f"{BASE}/{sym}/{t.year}/{m:02d}/{t.day:02d}/{t.hour:02d}h_ticks.bi5"


def _next_month(t):
    return (t.replace(day=28) + dt.timedelta(days=4)).replace(day=1, hour=0)


def _closed(t):
    """Hours when these markets never trade: all of Saturday and Sunday before 20:00 UTC."""
    return t.weekday() == 5 or (t.weekday() == 6 and t.hour < 20)


class DukascopySource:
    def __init__(self, sym, data_dir, bootstrap_months=24, log=print):
        self.sym, self.dir, self.boot, self.log = sym, data_dir, bootstrap_months, log
        self.csv = os.path.join(data_dir, f"{sym}_h1.csv")
        self.meta = os.path.join(data_dir, f"{sym}_meta.json")

    def _load(self):
        if os.path.exists(self.csv):
            df = pd.read_csv(self.csv, index_col=0)
            df.index = pd.to_datetime(df.index, utc=True)
            return df
        return pd.DataFrame(columns=['open', 'high', 'low', 'close', 'volume'])

    def through(self):
        if os.path.exists(self.meta):
            return pd.Timestamp(json.load(open(self.meta))['final_through_utc'])
        return None

    def update(self, now=None, max_requests=1500):
        """Fetch every hour that has ended since the cache's last final hour. Returns the number of new bars."""
        now = now or dt.datetime.now(UTC)
        scale = SCALE[self.sym]
        th = self.through()
        if th is None:
            y, m = now.year, now.month - self.boot
            while m <= 0:
                y, m = y - 1, m + 12
            cur = dt.datetime(y, m, 1, tzinfo=UTC)
            self.log(f"{self.sym}: first run, loading history from {cur:%Y-%m-%d}")
        else:
            cur = th.to_pydatetime()
        parts, nreq, err = [], 0, None
        t0 = time.monotonic()
        try:
          while nreq < max_requests:
            if time.monotonic() - RUN_START > FETCH_BUDGET_S:
                self.log(f"{self.sym}: download time budget used up at {cur:%Y-%m-%d %H:00}, the next run carries on")
                break
            if nreq and nreq % 10 == 0:
                self.log(f"{self.sym}: {nreq} files fetched, now at {cur:%Y-%m-%d %H:00} ({time.monotonic() - t0:.0f}s)")
            ms = cur.replace(day=1, hour=0)
            if cur == ms and _next_month(ms) <= now - dt.timedelta(hours=6):
                raw = _get(_url(self.sym, cur, 'month')); nreq += 1
                if raw is not None:
                    parts.append(_candles(raw, cur, scale)); cur = _next_month(ms); continue
            ds = cur.replace(hour=0)
            if cur == ds and ds + dt.timedelta(days=1) <= now - dt.timedelta(hours=2):
                raw = _get(_url(self.sym, cur, 'day')); nreq += 1
                if raw is not None:
                    parts.append(_to_h1(_candles(raw, cur, scale))); cur = ds + dt.timedelta(days=1); continue
            end = cur + dt.timedelta(hours=1)
            if end > now - dt.timedelta(minutes=3):
                break
            if _closed(cur):
                cur = end   # market shut: nothing to fetch
                continue
            raw = _get(_url(self.sym, cur, 'hour')); nreq += 1
            if raw is None and now - end < PUBLISH_GRACE:
                break   # not published yet; try again on the next run
            if raw:
                parts.append(_ticks_h1(raw, cur, scale))
            cur = end
        except Exception as e:   # feed unreachable or too slow: keep what was fetched, report the error after saving
            err = e
            self.log(f"{self.sym}: download failed at {cur:%Y-%m-%d %H:00} after {nreq} files: {e!r}")
        new = pd.concat([p for p in parts if len(p)]) if any(len(p) for p in parts) else None
        df = self._load()
        if new is not None:
            new.index = pd.to_datetime(new.index, utc=True)
            df = pd.concat([df, new]) if len(df) else new
            df = df[~df.index.duplicated(keep='last')].sort_index()
            os.makedirs(self.dir, exist_ok=True)
            df.to_csv(self.csv, float_format='%.5f', date_format='%Y-%m-%dT%H:%M:%SZ')
        os.makedirs(self.dir, exist_ok=True)
        json.dump({'final_through_utc': pd.Timestamp(cur).strftime('%Y-%m-%dT%H:%M:%SZ'),
                   'requests_last_run': nreq}, open(self.meta, 'w'))
        if err is not None:
            raise RuntimeError(f"price feed: {err!r}")
        return 0 if new is None else len(new)

    def h1(self):
        """Cached hourly bars in broker time (New York time + 7 hours, as in the backtests) and the time up to
        which they are final, also in broker time."""
        df = self._load()
        df.index = to_broker(df.index)
        return df.astype(float), to_broker(pd.DatetimeIndex([self.through()]))[0]


def to_broker(idx_utc):
    idx = pd.DatetimeIndex(idx_utc)
    if idx.tz is None:
        idx = idx.tz_localize('UTC')
    return idx.tz_convert('America/New_York').tz_localize(None) + pd.Timedelta(hours=7)
