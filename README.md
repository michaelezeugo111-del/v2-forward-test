# v2 forward tester (free, runs on its own)

Paper trading only. No broker is connected, no order is ever sent and nothing is paid for.
It runs the v2 ensemble (the rules tested in v2 and v4, unchanged) on live prices and keeps a paper account per market.

## What it does

- **Every hour**, GitHub runs it for free on its own computers, so yours can be off.
- It fetches the newest prices from OANDA's one-minute data in public GitHub repositories (the bunqii/OANDA_* data the v2 and v4 backtests used; no account, no key) and builds the H4 bars in broker time (New York + 7 hours), as the backtests did.
- **If OANDA's data stops** (it did on Dec 11, 2026), each market switches by itself, once OANDA is more than 72 trading hours behind, to Dukascopy's free prices from the first missing hour: a public GitHub copy of Dukascopy's hourly bars (refreshed every 6 hours), plus Dukascopy's own feed for the latest hours when it answers. Dukascopy's bid prices are raised by the gap measured against OANDA's mid prices just before the switch (gold about $0.23, silver $0.02, USDJPY 0.002), so stops and channels carry on smoothly. The switch hour and gap are saved in data/<market>_switch.json and never change, so bars already logged stay as they are. See fwd/fallback.py.
- That data is updated about once a day, usually a few hours after the 17:00 New York close, so each day's bars reach the log the next morning (UTC). The results are the same as with live prices; they just arrive later. Don't use this log to place real trades on time.
- It replays the v2 rules over every bar since the forward start, using the same engine as the backtest (with costs and swap), and saves what is new:
  - **STATUS.md:** each market's equity, open positions with the stop to place, and any buy due at the next bar's open.
  - **logs/bars.csv:** every completed H4 bar with each system's signal, whether it is in a trade and its stop, as known when the bar closed.
  - **logs/events.csv:** buy signals, buys, sells, and any mismatch.
  - **logs/trades.csv:** every closed trade with entry, exit, reason, cost, swap, P&L and R.
  - **reports/week-YYYY-MM-DD.md:** a weekly report, also posted as a GitHub issue so it arrives by email.
- Because each run replays all bars from the start, a late or missed run changes nothing; the next run catches up.
  Each run also checks that trades it logged earlier still come out the same, and logs a MISMATCH if not.

**Markets:** gold, plus silver and USDJPY as optional extras (the two best second markets in v4). Each has its own $10,000 paper account at 1% risk per signal set, so each can be compared with its own backtest.
Turn a market off with `enabled = false` in config.toml.

**Weekly report:** the week's P&L and trades; a check that every logged bar decision and trade matches a fresh backtest of the same bars; and the forward results against the 2007-2026 backtest (expected P&L and a 95% range for the same number of weeks, trades, win rate, average R), from reference.json.

## Setup (about 10 minutes, all free)

No password, API key or broker account is needed.

1. **GitHub account:** sign up at github.com if you don't have one.
2. **New repository:** on GitHub, press **New repository**, give it a name (for example `v2-forward-test`), and choose **Public** or **Private**.
   - Public is the safer choice: GitHub's runners are free without limit there. Anyone can then see the rules and the log.
   - Private uses about 600 of the 2,000 free minutes a month. Some people report that scheduled runs never start in private repositories on the free plan. If STATUS.md hasn't changed a few hours after step 5, switch the repository to public (Settings, bottom of the page).
3. **Upload the files:** on the new repository's page, press **uploading an existing file** and drag in everything in this `forward-test` folder: `fwd`, `tools`, `config.toml`, `reference.json`, `requirements.txt`, `README.md`. Press **Commit changes**.
   The `.github` folder is hidden on most computers and may not upload. Add it by hand: press **Add file**, then **Create new file**, type the name `.github/workflows/forward-test.yml`, paste in the contents of that file from this folder, and press **Commit changes**.
4. **Let it save its logs:** in the repository go to **Settings**, then **Actions**, then **General**. Under **Workflow permissions** choose **Read and write permissions** and press **Save**.
5. **First run:** open the **Actions** tab (press the green button if GitHub asks you to enable workflows), choose **v2 forward test** on the left, then **Run workflow**. The first run loads two years of history and takes a minute or two.
   STATUS.md appears in the repository when it finishes. From then on it runs every hour by itself.
6. **Emails:** GitHub emails you when a run fails. To get the weekly report by email, press **Watch** at the top of the repository and pick **All Activity** (or **Custom**, then **Issues**).

The forward test starts at the first H4 bar after that first run. To start from a date in the past instead, set `start` in config.toml before the first run.

## Settings (config.toml)

- `start`: forward start ("auto" = first run).
- `price_source`: "oanda_then_dukascopy" (default: OANDA until its data stops, then Dukascopy), "oanda" (OANDA only; fails once its data stops) or "dukascopy" (Dukascopy's own feed only; it has refused GitHub's servers at times).
- `switch_after_hours`: how many trading hours behind OANDA's data may fall before a market switches to Dukascopy (72; OANDA's usual lag was 20 to 65).
- `account_size`, `risk_per_signal_set_pct`: $10,000 and 1% by default, split across the four systems.
- Per market: `cost_model` or `cost_bp_roundtrip` (spread, slippage and commission per round trip) and `swap_long_pct_per_year`.
  Gold uses v2's own cost model ($0.40 + 1 basis point per ounce) and an FTMO-like swap of about 7.6% a year. Put your broker's long swap there if you know it.
- `weekly_issue = false` stops the weekly GitHub issue.

Edit the file on GitHub (open it, press the pencil, then **Commit changes**). Changing costs or swap after the start recalculates past trades, so the log will show MISMATCH lines for them; that is expected.

## How closely it follows the backtest

- `tools/replay_check.py` ran the tester hour by hour over June 1 to Dec 2, 2026, as if it had been switched on then (with 10% of runs skipped), and compared everything it logged with one backtest of the same bars using the original v2 code. Result: replay-check/replay_check.md.
- The OANDA fetcher was run live from scratch: its two years of hourly bars for all three markets were identical to the backtest data (largest price difference 0).
- `replay-check/source_compare_gold.txt`: Dukascopy's gold prices against OANDA's over July 6 to Nov 12, 2026. H4 closes differ by a median of $0.32, and the v2 signals and trades were identical, so switching source doesn't change gold's results.
- `tools/test_dukascopy.py` tests the Dukascopy fetcher offline against made-up files in its format.
- `tools/test_fallback.py` tests the switch from OANDA to Dukascopy offline: when it switches, the measured gap, the GitHub copy and Dukascopy's feed each alone, the failure after 96 trading hours, and that logged bars never change.

## Limits

- Paper fills are the backtest's fills: entries at the next bar's open, stops at the stop price (or the open if it gaps through), channel exits at the bar's close, with the costs in config.toml on top. Real slippage on a fast market can be worse.
- Swap is a fixed yearly rate from config.toml, charged per night held, not your broker's exact daily swap.
- USDJPY's P&L is counted as a percentage of the account, as in v4, without converting yen to dollars.
- The OANDA data is a free public project with no service promise, and it stopped updating on Dec 11, 2026. The Dukascopy copy on GitHub is another free project with no promise either; Dukascopy's own feed backs it up. If every source falls more than 96 trading hours behind, the run fails and GitHub emails you; nothing is lost, and the next working run catches up.
- After a switch, prices are Dukascopy's (bid, raised by the measured gap). Over June 1 to Dec 11, 2026 they gave the same trades as OANDA's for gold (13 of 13) and the same entries for silver (10 of 10); for USDJPY 28 of 33 trades matched, the rest coming from breakouts a few hundredths of a yen from the line.
- GitHub can start scheduled runs late when it is busy. That only delays the log; the results don't change.
- Prices are OANDA mid prices (as in the backtests), so they can differ slightly from your broker's chart.

## Running it yourself (optional)

```
pip install -r requirements.txt
python -m fwd.run
python tools/test_dukascopy.py
python tools/test_fallback.py
```

## Files

- `fwd/strategy.py`: the v2 rules and engine (copied from v2/code/strat2.py and engine2.py; proven identical by the replay check).
- `fwd/fallback.py`: the default price source, OANDA then Dukascopy. `fwd/oanda_github.py`: OANDA fetching and cache. `fwd/dukascopy.py`: Dukascopy's own feed. `fwd/run.py`: one hourly run. `fwd/report.py`: the weekly report.
- `.github/workflows/forward-test.yml`: the schedule.
- `reference.json`: the backtest's weekly figures per market (tools/make_reference.py).
- `tools/`: replay check, fetcher test, reference builder and the data-source comparison (these need the backtest data and are not run on GitHub).
