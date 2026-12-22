"""OANDA prices first, Dukascopy's after OANDA's free data stops updating (default price source since Dec 2026).

Why: the bunqii/OANDA_* repositories stopped updating on Dec 11-12, 2026, so every run failed its staleness check.

How it works, per market:
- OANDA's one-minute data (fwd/oanda_github.py) stays the source for as long as it keeps up.
- Once it falls more than `switch_after_hours` trading hours behind (default 72; its normal lag was 20 to 65), the
  tester switches this market to Dukascopy from the first hour OANDA is missing, and records that hour in
  data/<SYMBOL>_switch.json. The switch is permanent, so bars already logged never change: if OANDA comes back
  later it is ignored for the hours after the switch.
- Dukascopy hours come from two places, both Dukascopy's free BID prices:
    1. a public GitHub copy (athanor123/dukascopy-data, whole UTC days of hourly bars, refreshed every 6 hours by
       its own GitHub Actions job). GitHub's servers can always reach it.
    2. Dukascopy's own feed (fwd/dukascopy.py) for the hours after the copy ends, so the log is at most a few
       hours behind when Dukascopy answers. If it refuses (as it did on Dec 3), the copy alone is used.
- Dukascopy's prices are BID prices; OANDA's are mid prices, a little higher. At the switch the tester measures the
  median gap between the two over the 500 hours before it (gold about $0.23, silver $0.02, USDJPY 0.002) and adds
  it to every Dukascopy price, so stops and channels carry on smoothly. The gap is saved and never changes. If the
  GitHub copy can't be reached at the switch, the gaps measured when this was built are used (DEFAULT_GAP).
- The run still fails (and GitHub emails you) if every source is more than 96 trading hours behind, so missing
  prices are never hidden.
"""
import datetime as dt
import gzip
import io
import json
import os

import pandas as pd

from . import dukascopy as D
from .oanda_github import OandaGithubSource, STALE_MARKET_HOURS, _closed, _get

MIRROR = "https://raw.githubusercontent.com/athanor123/dukascopy-data/main/historique/OANDA_{sym}_1h.csv.gz"
UTC = dt.timezone.utc
COLS = ['open', 'high', 'low', 'close', 'volume']
OFFSET_HOURS = 500          # hours before the switch used to measure the OANDA - Dukascopy price gap
DIRECT_MAX_REQUESTS = 60    # Dukascopy files per market per run (a day file per missed day, then hour files)
# Used only if the gap can't be measured at the switch (GitHub copy unreachable then): the median OANDA - Dukascopy
# close gap over the 500 hours before Dec 11, 2026, measured when this fallback was built.
DEFAULT_GAP = {'XAUUSD': 0.23, 'XAGUSD': 0.021, 'USDJPY': 0.002}


def trading_hours_between(a, b):
    return sum(1 for t in pd.date_range(a, b, freq='h', inclusive='left') if not _closed(t))


def mirror_h1(sym, now):
    """Dukascopy hourly bars (UTC) from the GitHub copy, and the hour up to which they are complete.
    The copy saves whole UTC days only, so its bars are complete up to the end of the last day it holds."""
    raw = _get(MIRROR.format(sym=sym))
    if raw is None:
        raise RuntimeError(f"{sym}: no Dukascopy copy on GitHub")
    a = pd.read_csv(io.BytesIO(gzip.decompress(raw)))
    if a.empty:
        raise RuntimeError(f"{sym}: the Dukascopy copy on GitHub is empty")
    a.index = pd.to_datetime(a['t'], unit='s', utc=True)
    a = a.rename(columns=dict(o='open', h='high', l='low', c='close'))[['open', 'high', 'low', 'close']]
    a['volume'] = 0.0
    a = a[~a.index.duplicated(keep='last')].sort_index()
    through = min(a.index[-1].floor('D') + pd.Timedelta(days=1), pd.Timestamp(now).floor('D'))
    return a[a.index < through], through


class FallbackSource:
    def __init__(self, sym, data_dir, bootstrap_months=24, log=print, switch_after_hours=72, direct=True):
        self.sym, self.dir, self.log = sym, data_dir, log
        self.switch_after = switch_after_hours
        self.direct = direct
        self.oanda = OandaGithubSource(sym, data_dir, bootstrap_months, log)
        self.csv = os.path.join(data_dir, f"{sym}_dukascopy_h1.csv")       # raw Dukascopy BID bars, UTC
        self.sw = os.path.join(data_dir, f"{sym}_switch.json")

    # ---- saved state
    def _switch(self):
        return json.load(open(self.sw)) if os.path.exists(self.sw) else None

    def _load_duka(self):
        if os.path.exists(self.csv):
            df = pd.read_csv(self.csv, index_col=0)
            df.index = pd.to_datetime(df.index, utc=True)
            return df
        return pd.DataFrame(columns=COLS)

    def _save_duka(self, df, through):
        os.makedirs(self.dir, exist_ok=True)
        df.to_csv(self.csv, float_format='%.5f', date_format='%Y-%m-%dT%H:%M:%SZ')
        sw = self._switch()
        sw['dukascopy_through_utc'] = through.strftime('%Y-%m-%dT%H:%M:%SZ')
        json.dump(sw, open(self.sw, 'w'), indent=1)

    def through(self):
        sw = self._switch()
        if sw and sw.get('dukascopy_through_utc'):
            return max(pd.Timestamp(sw['dukascopy_through_utc']), pd.Timestamp(sw['switch_utc']))
        if sw:
            return pd.Timestamp(sw['switch_utc'])
        return self.oanda.through()

    # ---- one run
    def update(self, now=None):
        now = pd.Timestamp(now or dt.datetime.now(UTC))
        if now.tzinfo is None:
            now = now.tz_localize('UTC')
        sw = self._switch()
        if sw is None:
            oanda_error = None
            try:
                self.oanda.update(now, check_stale=False)
            except Exception as e:   # a failed download is fine if the other source covers it
                oanda_error = e
                self.log(f"{self.sym}: OANDA download failed: {e!r}")
            th = self.oanda.through()
            if th is None:
                raise RuntimeError(f"{self.sym}: no OANDA history to start from: {oanda_error!r}")
            behind = trading_hours_between(th, now.floor('h'))
            if behind <= self.switch_after:
                if oanda_error is not None:
                    raise oanda_error
                return 0
            self.log(f"{self.sym}: OANDA data is {behind} trading hours behind (since {th:%Y-%m-%d %H:%M} UTC); "
                     "switching to Dukascopy from that hour on")
            sw = self._start_switch(th, now)
        n = self._update_duka(now, sw)
        th = self.through()
        behind = trading_hours_between(th, now.floor('h'))
        if behind > STALE_MARKET_HOURS:
            raise RuntimeError(f"no source has prices after {th:%Y-%m-%d %H:%M} UTC ({behind} trading hours behind): "
                               "OANDA's data and Dukascopy (GitHub copy and own feed) have all stopped")
        self.log(f"{self.sym}: prices complete up to {th:%Y-%m-%d %H:%M} UTC (OANDA until "
                 f"{sw['switch_utc'][:16].replace('T', ' ')} UTC, Dukascopy after; {n} new hours)")
        return n

    def _start_switch(self, th, now):
        """Fix the switch hour and the OANDA - Dukascopy price gap (measured on the hours before the switch)."""
        offset, n_overlap = DEFAULT_GAP.get(self.sym, 0.0), 0
        try:
            a, _ = mirror_h1(self.sym, now)
            o = self.oanda._load()
            j = o[['close']].join(a[['close']], rsuffix='_d', how='inner')
            j = j[j.index < th].tail(OFFSET_HOURS)
            n_overlap = len(j)
            if n_overlap >= 100:
                offset = float((j['close'] - j['close_d']).median())
        except Exception as e:
            self.log(f"{self.sym}: could not measure the OANDA - Dukascopy price gap ({e!r}); using {offset:g}")
        sw = dict(switch_utc=th.strftime('%Y-%m-%dT%H:%M:%SZ'), offset_added_to_dukascopy=round(offset, 6),
                  offset_measured_on_hours=n_overlap, switched_at_utc=now.strftime('%Y-%m-%dT%H:%M:%SZ'))
        os.makedirs(self.dir, exist_ok=True)
        json.dump(sw, open(self.sw, 'w'), indent=1)
        how = f"median over {n_overlap} hours" if n_overlap >= 100 else "default, not measured"
        self.log(f"{self.sym}: Dukascopy prices will be raised by {offset:g} to match OANDA's ({how})")
        return sw

    def _update_duka(self, now, sw):
        start = pd.Timestamp(sw['switch_utc'])
        df = self._load_duka()
        th = self.through()
        n_before = len(df)
        errors = []
        # 1. the GitHub copy of Dukascopy's hourly bars (whole days)
        try:
            a, a_th = mirror_h1(self.sym, now)
            if a_th > th:
                new = a[(a.index >= start) & (a.index >= th)]
                df = pd.concat([df[df.index < th], new]) if len(df) else new
                th = a_th
        except Exception as e:
            errors.append(f"GitHub copy: {e!r}")
        # 2. Dukascopy's own feed for the hours after that (also covers the copy being late or gone)
        if self.direct and trading_hours_between(th, now.floor('h')) > 0:
            tmp = os.path.join(self.dir, f".{self.sym}_direct")
            os.makedirs(tmp, exist_ok=True)
            src = D.DukascopySource(self.sym, tmp, log=self.log)
            json.dump({'final_through_utc': th.strftime('%Y-%m-%dT%H:%M:%SZ')}, open(src.meta, 'w'))
            if os.path.exists(src.csv):
                os.remove(src.csv)
            try:
                src.update(now.to_pydatetime(), max_requests=DIRECT_MAX_REQUESTS)
            except Exception as e:
                errors.append(f"Dukascopy feed: {e!r}")
            d_th = src.through()
            if os.path.exists(src.csv) and d_th is not None and d_th > th:
                new = src._load()
                new = new[(new.index >= th) & (new.index < d_th) & (new.index >= start)]
                ref = df['close'].iloc[-1] if len(df) else self.oanda._load()['close'].iloc[-1]
                if len(new) and not 0.8 < new['close'].median() / ref < 1.25:   # wrong price scale: never use it
                    errors.append(f"Dukascopy feed: prices around {new['close'].median():g} don't fit the last "
                                  f"known price {ref:g}; ignored")
                else:
                    df = pd.concat([df[df.index < th], new]) if len(df) else new
                    th = d_th
            for f in (src.csv, src.meta):
                if os.path.exists(f):
                    os.remove(f)
            os.rmdir(tmp)
        for e in errors:
            self.log(f"{self.sym}: {e}")
        df = df[~df.index.duplicated(keep='last')].sort_index()
        self._save_duka(df[COLS].astype(float) if len(df) else df, th)
        return len(df) - n_before

    def h1(self):
        """Hourly bars in broker time (New York + 7 hours) and the time up to which they are complete."""
        o = self.oanda._load()
        sw = self._switch()
        if sw is not None:
            start = pd.Timestamp(sw['switch_utc'])
            d = self._load_duka()
            d = d[d.index >= start].copy()
            off = float(sw.get('offset_added_to_dukascopy', 0.0))
            d[['open', 'high', 'low', 'close']] = (d[['open', 'high', 'low', 'close']] + off).round(6)
            o = pd.concat([o[o.index < start], d])
        o = o[~o.index.duplicated(keep='last')].sort_index()
        o.index = D.to_broker(o.index)
        return o[COLS].astype(float), D.to_broker(pd.DatetimeIndex([self.through()]))[0]
