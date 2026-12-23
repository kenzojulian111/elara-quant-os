"""Offline one-symbol replay. Broker/account files are separate from the daemon by default."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from trading_core.coordination.paper_audit import PaperAuditRepository
from trading_core.market.replay_engine import CSVReplayEngine
from trading_core.orchestration.paper_pipeline import PaperPipelineConfig
from trading_core.orchestration.paper_runner import PaperTradingRunner


def main() -> int:
    parser = argparse.ArgumentParser(description="Replay OHLCV on a spot paper account.")
    parser.add_argument("csv", help="CSV with timezone-aware timestamp, open, high, low, close, volume")
    parser.add_argument("--symbol", default="BTC/USDT")
    parser.add_argument("--ledger", default="runtime/replay_ledger.jsonl")
    parser.add_argument("--state", default="runtime/replay_account.json")
    parser.add_argument("--initial-cash", type=float, default=1000)
    parser.add_argument("--fee-bps", type=float, default=10)
    parser.add_argument("--slippage-bps", type=float, default=5)
    parser.add_argument("--participation-rate", type=float, default=0.1)
    parser.add_argument("--max-market-gap-sec", type=float, default=900.0)
    args = parser.parse_args()
    if len({Path(p).resolve() for p in (args.csv, args.ledger, args.state)}) != 3:
        parser.error("use separate files for CSV, ledger and account")
    try:
        config = PaperPipelineConfig(
            symbol=args.symbol, ledger_path=args.ledger, paper_state_path=args.state,
            initial_cash=args.initial_cash, fee_bps=args.fee_bps, slippage_bps=args.slippage_bps,
            participation_rate=args.participation_rate, historical_replay=True,
        )
        runner = PaperTradingRunner.with_trend_strategy(config=config, max_market_gap_sec=args.max_market_gap_sec)
        report = runner.run(CSVReplayEngine(args.csv, args.symbol, strict=True))
        account = runner.pipeline.broker.snapshot()
        # Holds and vetoes have a trace even when no order reached the broker.
        latest = PaperAuditRepository(runner.pipeline.ledger).recent_rows(limit=1) if report.processed_states else []
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    ok = report.ok and report.processed_states > 0
    print(json.dumps({
        "status": "ok" if ok else "market_data_rejected",
        "processed_states": report.processed_states,
        "latest_trace_id": latest[0]["trace_id"] if latest else None,
        "rejected_states": report.rejected_states,
        "orders_submitted": sum(r.status == "paper_open" for r in report.receipts),
        "orders_rejected": sum(r.status == "paper_rejected" for r in report.receipts),
        "executions": len(report.fills),
        "open_positions": len(account["positions"]),
        "pending_orders": sum(order["status"] in {"open", "partially_filled"} for order in account["orders"].values()),
        **{k: account[k] for k in ("cash", "equity", "fees", "realized_pnl", "unrealized_pnl")},
    }, allow_nan=False))
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
