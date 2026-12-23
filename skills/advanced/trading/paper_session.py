"""The trader's paper-only bridge to the same governed pipeline used for CSV replay."""
from dataclasses import asdict
from pathlib import Path

from trading_core.orchestration.paper_pipeline import PaperPipelineConfig
from trading_core.orchestration.paper_runner import PaperTradingRunner


class PaperSession:
    def __init__(self, runner: PaperTradingRunner, feed: str):
        self.runner = runner
        self.pipeline = runner.pipeline
        self.feed = feed

    @classmethod
    def from_config(cls, cfg):
        if cfg.MODE.lower() != "paper":
            raise ValueError("paper session requires paper mode")
        root = Path(cfg.BASE_DIR)
        config = PaperPipelineConfig(
            paper_state_path=str(root / cfg.PAPER_ACCOUNT_PATH),
            ledger_path=str(root / cfg.PAPER_LEDGER_PATH),
            symbol=cfg.PAPER_SYMBOL,
            strategy_enabled=cfg.PAPER_STRATEGY_ENABLED,
            historical_replay=cfg.PAPER_FEED == "csv",
            initial_cash=cfg.INITIAL_CAPITAL,
            fee_bps=cfg.PAPER_FEE_BPS,
            slippage_bps=cfg.PAPER_SLIPPAGE_BPS,
            participation_rate=cfg.PAPER_PARTICIPATION_RATE,
            risk_per_trade_pct=cfg.DEFAULT_RISK_PERCENTAGE / 100.0,
            max_drawdown_pct=cfg.MAX_DRAWDOWN_PCT,
        )
        runner = PaperTradingRunner.with_trend_strategy(config=config, max_market_gap_sec=cfg.PAPER_MAX_GAP_SEC)
        return cls(runner, cfg.PAPER_FEED)

    def metrics(self):
        account = self.pipeline.broker.snapshot()
        drawdown = max(0.0, 100.0 * (1 - account["equity"] / account["peak_equity"]))
        return {
            **{key: account[key] for key in ("equity", "cash", "available_cash", "realized_pnl", "unrealized_pnl", "fees")},
            "open_positions": len(account["positions"]),
            "pending_orders": sum(o["status"] in {"open", "partially_filled"} for o in account["orders"].values()),
            "global_drawdown_pct": drawdown,
            "global_risk_blocked": drawdown >= self.pipeline.config.max_drawdown_pct,
            "paper_last_candle": account["timestamps"].get(self.pipeline.symbol),
            "paper_feed": self.feed,
            "paper_strategy_enabled": self.pipeline.config.strategy_enabled,
        }

    def submit_limit(self, command):
        return self.pipeline.submit_manual(command)

    def cancel_all(self):
        return self.pipeline.cancel_all()

    def flatten(self, command):
        broker = self.pipeline.broker
        fills, created = broker.flatten_once(command["execution_id"])
        if created and fills:
            self.pipeline.record_fills(fills)
            self.pipeline.record_mark(broker.snapshot())
        return {"status": "flattened", "fills": fills}

    def process_market(self, state, *, allow_entries):
        receipts = self.runner.process_market(state, allow_entries=allow_entries)
        return {"receipts": [asdict(receipt) for receipt in receipts], "fills": self.pipeline.last_fills}
