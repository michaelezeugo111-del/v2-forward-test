# Replay check and sample output

- replay_check.md / .json: the tester run hour by hour from June 1 to Dec 2, 2026 (3,473 runs, 373 skipped at random), compared with one backtest of the same bars using the original v2 code. Every bar decision and every closed trade matched.
- source_compare_gold.txt: Dukascopy gold (what the tester uses live) against OANDA gold (the v4 data), July 6 to Nov 12, 2026.
- sample-output/: what the replay left behind (STATUS.md, trades.csv, events.csv and the last weekly report). The replay used OANDA prices, so live numbers from Dukascopy will differ by cents.
