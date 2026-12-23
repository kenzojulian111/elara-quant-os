# Offline walk-forward backtest

Run from the repository root in the project Python environment. This command uses an isolated in-memory paper broker. It reads local CSV files and writes a JSON report to stdout. It has no exchange adapter and never promotes strategies or changes the daemon account.

~~~sh
python scripts/run_quant_backtest.py market.csv --symbol BTC/USDT --train-bars 120 --test-bars 30 --simulations 500 --seed 42
~~~

Each file must contain one symbol and strictly increasing, timezone-aware OHLCV data. The optional `symbol` column must match the requested symbol. The default gap limit of 900 seconds suits intraday data. Set `--max-market-gap-sec` to match your chosen cadence. Use at least one full training window plus one full test window, 150 bars with the defaults.

~~~csv
timestamp,open,high,low,close,volume
2025-01-01T00:00:00Z,100,101,99,100.5,240
2025-01-01T00:01:00Z,100.5,102,100,101,310
~~~

For pairwise return correlations, add one or more `--peer SYMBOL=CSV` options. Peers contribute to diagnostics only.

~~~sh
python scripts/run_quant_backtest.py btc.csv --peer ETH/USDT=eth.csv --peer SOL/USDT=sol.csv --fee-bps 10 --slippage-bps 5 --risk-fraction 0.01
~~~

## How the simulation works

1. The evaluator recomputes indicators and regimes using only candles up to each close. It ignores any regime labels in the CSV. Indicators stay warm across windows, with a 26-bar initial warmup.
2. Each training window compares 10- and 20-bar regime lookbacks in separate accounts. The score equals net return in percentage points minus maximum drawdown in percentage points. Ties favor 10 bars. Each choice remains fixed until the next test window. The last test window may be shorter. Training accounts never contribute fills or equity to the reported test account.
3. Trend following handles trending regimes. Mean reversion handles ranges. Transition and unknown regimes suppress new entries. The opening strategy keeps managing an existing position across regime changes and window boundaries. Only long spot positions are simulated.
4. The contextual risk engine scales the loss budget for confidence, volatility and liquidity. The governor and final reasoner must approve the signal. The default loss budget is 1% of equity, capped at 2%. Units reflect stop distance, estimated exit slippage and both fees. Gross cash consumed is capped at 25% of equity. Price gaps and limited liquidity can exceed the estimated loss. Average volume at or below `--thin-volume` (default 100 base units) blocks new entries. Set this threshold to suit the instrument and bar interval.
5. A limit entry is eligible on the following candle only. Unfilled quantities expire. Limit exits remain pending. The shared broker models partial fills, stop priority and costs. Protection begins on the candle after the opening fill. At the last close of each training account and of the full test account, the broker cancels outstanding orders and liquidates remaining inventory at the last mark less slippage and fees without a volume cap. These fills have reason `flatten`.

## Reading the report

- `folds` gives training scores, selected lookbacks and non-overlapping test results. Each fold measures drawdown from that fold's starting equity. The aggregate `out_of_sample` uses one continuous account, including any drawdown carried from earlier folds.
- `out_of_sample.strategies` groups partial sales by opening order and attributes net P&L to the opening strategy. Fees are already included in net P&L. Fill records show the originating signal time, regime and approved risk fraction. A strategy with zero trades contributes zero P&L. Its zero win rate conveys no performance evidence.
- `correlations` matches both start and end timestamps of consecutive close returns inside the test period. Correlation is null for constant returns or fewer than three matched intervals. A coefficient of 0.75 or higher flags possible concentration. Inspect the interval count before interpreting the flag.
- `monte_carlo` samples net test-bar returns independently with replacement for the same horizon. The median and 95th percentile describe maximum drawdown. `limit_hit_rate` is a fraction from 0 to 1. This diagnostic ignores serial dependence and does not rerun the strategy or risk controls. Flat equity produces `no_equity_variation`. The report cannot establish future profitability.

Run the isolated regression tests with `python -m pytest -q tests/test_quant_backtest.py tests/test_paper_broker.py`.
