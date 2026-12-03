# Replay check, Jun 01 to Dec 03, 2026 (broker time)

3473 simulated hourly runs, 373 skipped at random. History given to the tester: 24 months. Backtest: original v2 engine2.py + strat2.py on all OANDA history since 2006.

## Gold

- 793 H4 bars x 4 systems = 3172 bar decisions: 0 signal differences, 0 in-trade differences
- Closed trades: 13 match the backtest exactly (entry, exit time, P&L to the cent), 0 differ; 0 still open at the end
- Closed-trade P&L: logged $-28.32, backtest $-28.33

## Silver (optional extra)

- 793 H4 bars x 4 systems = 3172 bar decisions: 0 signal differences, 0 in-trade differences
- Closed trades: 10 match the backtest exactly (entry, exit time, P&L to the cent), 0 differ; 0 still open at the end
- Closed-trade P&L: logged $-64.98, backtest $-64.95

## USDJPY (optional extra)

- 795 H4 bars x 4 systems = 3180 bar decisions: 0 signal differences, 0 in-trade differences
- Closed trades: 27 match the backtest exactly (entry, exit time, P&L to the cent), 0 differ; 4 still open at the end
- Closed-trade P&L: logged $52.84, backtest $52.82

Weekly reports written during the replay: 26. MISMATCH events: 0.
