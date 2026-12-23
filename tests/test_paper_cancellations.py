import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

from trading_core.coordination.paper_audit import PaperAuditRepository
from trading_core.data_contracts import MarketState, StrategyDecision
from trading_core.orchestration.paper_pipeline import PaperPipelineConfig
from trading_core.orchestration.paper_runner import PaperTradingRunner


class PaperCancellationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.pipeline = PaperTradingRunner.with_trend_strategy(
            config=PaperPipelineConfig(
                ledger_path=str(Path(tmp.name) / "ledger.jsonl"),
                paper_state_path=str(Path(tmp.name) / "account.json"),
                historical_replay=True,
            )
        ).pipeline
        self.market = MarketState(
            datetime(2026, 1, 1, tzinfo=timezone.utc), "BTC/USDT", 100, 102, 99, 100, 10,
            trend="bullish", volatility="normal", liquidity="deep",
        )
        strategy = self.pipeline._get_strategy(self.pipeline.strategy_id)
        strategy.decide = self.decide = Mock(return_value=StrategyDecision("enter_long", 0.9, 95, 105))
        self.entry, = self.pipeline.process_state(self.market)
        self.decide.return_value = StrategyDecision("hold", 0)

    def advance(self, *, volume=0.1, low=99, **kwargs):
        self.market = replace(self.market, ts=self.market.ts + timedelta(minutes=1), volume=volume, low=low)
        return self.pipeline.process_state(self.market, **kwargs)

    def assert_entry_cancelled(self):
        order = self.pipeline.broker.snapshot()["orders"][self.entry.execution_id]
        self.assertEqual("cancelled", order["status"])
        cancellations = [event for event in self.pipeline.ledger.read() if event["event_type"] == "paper_cancel"]
        self.assertEqual([order], [event["payload"] for event in cancellations])
        replay = PaperAuditRepository(self.pipeline.ledger).replay(self.entry.trace_id)
        self.assertTrue(replay.integrity_ok)
        self.assertEqual("paper_cancelled", replay.execution["status"])

    def test_operator_pause_records_one_cancellation(self):
        self.advance(operator_allows_trading=False)
        self.assert_entry_cancelled()

    def test_partial_stop_records_cancellation_before_strategy_is_skipped(self):
        self.advance()
        self.advance(low=94, volume=0.05)
        self.assertTrue(self.pipeline.broker.snapshot()["positions"]["BTC/USDT"]["stopping"])
        self.assert_entry_cancelled()

    def test_stop_without_volume_records_cancellation_with_strategy_disabled(self):
        self.advance()
        self.pipeline.config.strategy_enabled = False
        self.advance(low=94, volume=0)
        self.assertEqual([], self.pipeline.last_fills)
        self.assert_entry_cancelled()

    def test_strategy_exit_cancels_remaining_entry(self):
        self.decide.return_value = StrategyDecision("exit", 0.9)
        exit_receipt, = self.advance()
        self.assertEqual("exit", exit_receipt.direction)
        self.assertEqual("paper_open", exit_receipt.status)
        self.assert_entry_cancelled()
