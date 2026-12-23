"""Run Elara's offline walk-forward evaluation against strict CSV inputs."""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from trading_core.evaluation.quant_backtest import BacktestConfig, walk_forward
from trading_core.market.replay_engine import CSVReplayEngine


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Walk-forward backtest using an isolated paper account.")
    parser.add_argument("csv", help="Timezone-aware timestamp, open, high, low, close, volume")
    parser.add_argument("--symbol", default="BTC/USDT")
    parser.add_argument(
        "--peer", action="append", default=[], metavar="SYMBOL=CSV", help="Additional correlation series"
    )
    defaults = BacktestConfig()
    parser.add_argument("--train-bars", type=int, default=defaults.train_bars)
    parser.add_argument("--test-bars", type=int, default=defaults.test_bars)
    parser.add_argument("--initial-cash", type=float, default=defaults.initial_cash)
    parser.add_argument("--fee-bps", type=float, default=defaults.fee_bps)
    parser.add_argument("--slippage-bps", type=float, default=defaults.slippage_bps)
    parser.add_argument("--participation-rate", type=float, default=defaults.participation_rate)
    parser.add_argument(
        "--risk-fraction", type=float, default=defaults.risk_fraction, help="Loss budget, 0.01 means 1%%"
    )
    parser.add_argument("--max-drawdown-pct", type=float, default=defaults.max_drawdown_pct)
    parser.add_argument("--max-market-gap-sec", type=float, default=defaults.max_market_gap_sec)
    parser.add_argument("--thin-volume", type=float, default=defaults.thin_volume, help="Minimum average base volume")
    parser.add_argument("--simulations", type=int, default=defaults.simulations)
    parser.add_argument("--seed", type=int, default=defaults.seed)
    args = vars(parser.parse_args(argv))
    source, symbol = args.pop("csv"), args.pop("symbol")
    if not symbol.strip():
        parser.error("symbol required")
    peers = []
    for pair in args.pop("peer"):
        name, _, path = pair.partition("=")
        if not name.strip() or not path.strip():
            parser.error("use --peer SYMBOL=CSV")
        peers.append(CSVReplayEngine(path, name, strict=True))
    try:
        report = walk_forward(CSVReplayEngine(source, symbol, strict=True), BacktestConfig(**args), peers=peers)
        print(json.dumps(report, allow_nan=False, indent=2))
    except (ValueError, OSError, csv.Error, ArithmeticError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
