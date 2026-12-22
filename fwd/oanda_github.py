"""Free OANDA prices from public GitHub data repositories (no account, no key).

The repositories bunqii/OANDA_<SYMBOL>_<Name> hold OANDA's one-minute mid-price candles, one parquet file per month,
updated by an automated job about once a day (usually soon after each day's 17:00 New York close). They are the
same data the v2 and v4 backtests used, so the forward test sees exactly the prices the backtest was built on.
GitHub's own servers can always reach them, unlike Dukascopy's feed.

Hourly bars are cached in data/<SYMBOL>_h1.csv (UTC times). Each run downloads the month files from the cache's
last complete hour to now (usually just the current month, under 1 MB) and replaces those hours.
data/<SYMBOL>_meta.json records the hour up to which the bars are complete.
"""
import calendar
import datetime as dt
import io
import json
import os
import time
import urllib.error
import urllib.request

import pandas as pd

from .dukascopy import to_broker

REPO = {'XAUUSD': 'OANDA_XAUUSD_Gold', 'XAGUSD': 'OANDA_XAGUSD_Silver', 'USDJPY': 'OANDA_USDJPY_USDJPY'}
RAW = "https://raw.githubusercontent.com/bunqii/{repo}/main/1/{repo}_1_{y}-{m:02d}-01_to_{y}-{m:02d}-{d:02d}.parquet"
UA = "v2-forward-tester/1.1"
UTC = dt.timezone.utc
STALE_MARKET_HOURS = 96   # fail the run if the data is this many trading hours behind (normal lag: 20 to 65)


def _get(url, tries=4):
    """Bytes of the file, or None if it doesn't exist (404, e.g. a new month before its first update)."""
    for k in range(tries):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': UA})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if k == tries - 1:
                raise
        except Exception:
            if k == tries - 1:
                raise
        time.sleep(3 * (k + 1))


def _closed(t):
    """Hours when these markets never trade: all of Saturday and Sunday before 20:00 UTC."""
    return t.weekday() == 5 or (t.weekday() == 6 and t.hour < 20)


def month_url(sym, y, m):
    return RAW.format(repo=REPO[sym], y=y, m=m, d=calendar.monthrange(y, m)[1])


def m1_to_h1(raw):
    """One month file (one-minute candles, time in UTC seconds) -> hourly bars in UTC, and the last minute's time."""
    x = pd.read_parquet(io.BytesIO(raw))
    if x.empty:
        return x, None
    x.index = pd.to_datetime(x['time'], unit='s', utc=True)
    h1 = x.resample('1h').agg({'open': 'first', 'high': 'max', 'low': 'min', 'close': 'last', 'volume': 'sum'}).dropna()
    return h1, x.index[-1]


class OandaGithubSource:
    def __init__(self, sym, data_dir, bootstrap_months=24, log=print):
        if sym not in REPO:
            raise ValueError(f"{sym}: no OANDA data repository known for this market")
        self.sym, self.dir, self.boot, self.log = sym, data_dir, bootstrap_months, log
        self.csv = os.path.join(data_dir, f"{sym}_oanda_h1.csv")
        self.meta = os.path.join(data_dir, f"{sym}_oanda_meta.json")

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

    def update(self, now=None, check_stale=True):
        """Download the month files from the last complete hour to now. Returns the number of new hours.
        check_stale=False leaves the staleness check to the caller (fwd/fallback.py switches source instead)."""
        now = pd.Timestamp(now or dt.datetime.now(UTC))
        th = self.through()
        if th is None:
            first = (now.tz_convert('UTC').tz_localize(None).to_period('M') - self.boot)
            self.log(f"{self.sym}: first run, loading OANDA history from {first.start_time:%Y-%m-%d}")
        else:
            first = th.tz_convert('UTC').tz_localize(None).to_period('M')
        months = pd.period_range(first, now.tz_convert('UTC').tz_localize(None).to_period('M'), freq='M')
        parts, last_min = [], None
        for p in months:
            raw = _get(month_url(self.sym, p.year, p.month))
            if raw is None:
                continue
            h1, lm = m1_to_h1(raw)
            if len(h1):
                parts.append(h1)
                last_min = lm if last_min is None or lm > last_min else last_min
        df = self._load()
        n_new = 0
        if parts:
            new = pd.concat(parts)
            n_new = int((new.index > th).sum()) if th is not None else len(new)
            df = pd.concat([df[df.index < new.index[0]], new]) if len(df) else new
            df = df[~df.index.duplicated(keep='last')].sort_index()
            os.makedirs(self.dir, exist_ok=True)
            df.to_csv(self.csv, float_format='%.5f', date_format='%Y-%m-%dT%H:%M:%SZ')
        if last_min is not None:
            # an hour is complete once its last minute is in the file, or when it is the last hour before the
            # 17:00 New York daily close (the market shuts then, so no more minutes can come)
            th_new = (last_min + pd.Timedelta(minutes=1)).floor('h')
            if last_min.tz_convert('America/New_York').hour == 16:
                th_new = last_min.floor('h') + pd.Timedelta(hours=1)
            if th is None or th_new > th:
                th = th_new
        if th is None:
            raise RuntimeError(f"{self.sym}: no OANDA price files found")
        os.makedirs(self.dir, exist_ok=True)
        json.dump({'final_through_utc': th.strftime('%Y-%m-%dT%H:%M:%SZ'), 'files_last_run': len(months)},
                  open(self.meta, 'w'))
        behind = sum(1 for t in pd.date_range(th, now.floor('h'), freq='h', inclusive='left') if not _closed(t))
        if check_stale and behind > STALE_MARKET_HOURS:
            raise RuntimeError(f"OANDA data has not been updated since {th:%Y-%m-%d %H:%M} UTC "
                               f"({behind} trading hours behind)")
        self.log(f"{self.sym}: prices complete up to {th:%Y-%m-%d %H:%M} UTC ({n_new} new hours)")
        return n_new

    def h1(self):
        """Cached hourly bars in broker time (New York time + 7 hours, as in the backtests) and the time up to
        which they are complete, also in broker time."""
        df = self._load()
        df.index = to_broker(df.index)
        return df.astype(float), to_broker(pd.DatetimeIndex([self.through()]))[0]
