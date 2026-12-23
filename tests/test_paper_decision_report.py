import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

from trading_core.coordination.paper_audit import PaperAuditRepository
from trading_core.data_contracts import MarketState, StrategyDecision
from trading_core.intelligence.decision_report import build_decision_report
from trading_core.orchestration.paper_pipeline import PaperPipelineConfig
from trading_core.orchestration.paper_runner import PaperTradingRunner


class PaperDecisionReportTests(unittest.TestCase):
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
        self.repository = PaperAuditRepository(self.pipeline.ledger)
        self.market = MarketState(
            datetime(2026, 1, 1, tzinfo=timezone.utc),
            "BTC/USDT",
            100,
            102,
            99,
            100,
            10,
            trend="bullish",
            volatility="normal",
            liquidity="deep",
        )
        strategy = self.pipeline._get_strategy(self.pipeline.strategy_id)
        self.signal = StrategyDecision("enter_long", 0.9, 95, 105, ("ema_fast_above_slow",))
        self.decide = strategy.decide = Mock(return_value=self.signal)

    def process(self, **kwargs):
        self.pipeline.process_state(self.market, **kwargs)
        return self.repository.replay(self.repository.recent_rows(1)[0]["trace_id"])

    def test_report_separates_signal_confidence_from_final_confidence_and_fill_state(self):
        replay = self.process()
        report = build_decision_report(replay)
        self.assertEqual("approved", report["outcome"])
        self.assertEqual("enter_long", report["signal"])
        self.assertEqual(0.9, report["confidence"])
        self.assertEqual(replay.decision["reasoned_decision"]["confidence"], report["final_confidence"])
        self.assertEqual("trend", report["regime"])
        self.assertEqual("deep", report["liquidity"])
        self.assertEqual(0.0, report["risk"]["exposure_pct"])
        self.assertEqual("paper_open", report["execution_status"])
        self.assertEqual(replay.execution["execution_id"], report["execution_id"])
        self.assertEqual(replay.risk["risk_budget_pct"], report["risk"]["risk_budget_pct"])
        self.assertIn("fast EMA", report["summary"])
        self.assertEqual("strategy", report["factors"][0]["source"])
        self.assertEqual(len(report["reasons"]), len(set(report["reasons"])))
        self.assertEqual(report, json.loads(json.dumps(report, allow_nan=False)))

        self.market = replace(self.market, ts=self.market.ts + timedelta(minutes=1))
        self.decide.return_value = StrategyDecision("hold", 0, reasons=("trend_position_held",))
        self.process()  # Fill the resting order before disabling new entries.
        self.market = replace(self.market, ts=self.market.ts + timedelta(minutes=1))
        self.decide.return_value = StrategyDecision("exit", 0.6, reasons=("trend_long_exit_macd_flip",))
        exit_report = build_decision_report(self.process(operator_allows_trading=False))
        self.assertEqual("red", exit_report["governance"]["mode"])
        self.assertIsNone(exit_report["risk"]["approved"])
        self.assertEqual("approved", exit_report["outcome"])
        self.assertGreater(exit_report["risk"]["exposure_pct"], 0.0)
        self.assertEqual("paper_open", exit_report["execution_status"])
        refreshed = build_decision_report(self.repository.replay(replay.trace_id))
        self.assertEqual("paper_filled", refreshed["execution_status"])
        self.assertEqual(report, build_decision_report(replay))
        self.assertEqual(3, self.decide.call_count)

    def test_independent_drawdown_veto_beats_signal_and_governance(self):
        report = build_decision_report(self.process(current_drawdown_pct=19))
        self.assertEqual("blocked", report["outcome"])
        self.assertIs(False, report["risk"]["approved"])
        self.assertIs(True, report["governance"]["approved"])
        self.assertIn("19.00%", report["summary"])
        self.assertIn("drawdown_limit_reached", report["constraints"])
        self.assertIsNone(report["execution_id"])

    def test_governance_veto_explains_thin_liquidity(self):
        self.market = replace(self.market, liquidity="thin")
        report = build_decision_report(self.process())
        self.assertIs(True, report["risk"]["approved"])
        self.assertIs(False, report["governance"]["approved"])
        self.assertIn("thin liquidity", report["summary"])
        self.assertEqual("blocked", report["outcome"])
        self.assertIsNone(report["execution_id"])

    def test_reasoning_can_veto_despite_passing_risk_and_governance(self):
        self.decide.return_value = replace(self.signal, confidence=0.7)
        report = build_decision_report(self.process(current_drawdown_pct=9))
        self.assertIs(True, report["risk"]["approved"])
        self.assertIs(True, report["governance"]["approved"])
        self.assertEqual("blocked", report["outcome"])
        self.assertIn("capital preservation", report["summary"])
        self.assertIsNone(report["execution_status"])

    def test_supporting_signal_is_not_the_reason_for_a_loss_streak_veto(self):
        self.decide.return_value = replace(self.signal, reasons=("rsi_below_overbought",))
        for _ in range(3):
            self.pipeline.temporal.record_trade_outcome(self.pipeline.strategy_id, pnl_pct=-0.01)
        replay = self.process()
        report = build_decision_report(replay)
        self.assertEqual("blocked", report["outcome"])
        self.assertIn("rsi_below_overbought", report["reasons"])
        self.assertNotIn("rsi_below_overbought", report["constraints"])
        self.assertIn("3 consecutive losses", report["summary"])
        # Older ledgers also included technical comparisons as constraints.
        reasoning = dict(replay.decision["reasoned_decision"])
        reasoning["constraints"] = ["rsi_below_overbought", *report["constraints"]]
        legacy = replace(replay, decision=dict(replay.decision, reasoned_decision=reasoning))
        self.assertEqual(report["summary"], build_decision_report(legacy)["summary"])

    def test_broker_refusal_is_separate_from_engine_approval(self):
        self.decide.return_value = StrategyDecision("enter_short", 0.9, 105, 95, ("ema_fast_below_slow",))
        report = build_decision_report(self.process())
        self.assertEqual("approved", report["outcome"])
        self.assertEqual("paper_rejected", report["execution_status"])
        self.assertIn("short selling unavailable", report["summary"])

    def test_hold_is_neither_failed_risk_nor_a_missing_decision(self):
        self.decide.return_value = StrategyDecision("hold", 0, reasons=("trend_entry_conditions_not_met",))
        report = build_decision_report(self.process())
        self.assertEqual("hold", report["outcome"])
        self.assertEqual(0, report["confidence"])
        self.assertIsNone(report["risk"]["approved"])
        self.assertEqual("not_found", build_decision_report(self.repository.replay("unknown"))["outcome"])

    def test_a_broken_hash_chain_withholds_unverified_values(self):
        replay = self.process()
        path = Path(self.pipeline.config.ledger_path)
        path.write_text(path.read_text(encoding="utf-8").replace("BTC/USDT", "XYZ/USDT"), encoding="utf-8")
        report = build_decision_report(self.repository.replay(replay.trace_id))
        self.assertEqual("unverified", report["outcome"])
        self.assertIs(False, report["integrity_ok"])
        self.assertIsNone(report["signal"])
        self.assertIsNone(report["execution_id"])
        self.assertEqual([], report["reasons"])

    def test_partial_audit_never_implies_gate_approval_or_execution(self):
        replay = self.process()
        decision = dict(replay.decision, confidence=float("nan"))
        report = build_decision_report(replace(replay, decision=decision, market_data={}, risk=None, execution=None))
        self.assertEqual("incomplete", report["outcome"])
        self.assertIsNone(report["confidence"])
        self.assertIsNone(report["risk"]["approved"])
        self.assertIsNone(report["risk"]["exposure_pct"])
        self.assertIsNone(report["liquidity"])
        self.assertIsNone(report["execution_status"])
        json.dumps(report, allow_nan=False)

    def test_inconsistent_gate_records_cannot_confer_approval(self):
        replay = self.process()
        for gate in ("risk", "governance"):
            with self.subTest(gate=gate):
                decision = {**replay.decision, f"{gate}_approved": False}
                report = build_decision_report(replace(replay, decision=decision))
                self.assertEqual("incomplete", report["outcome"])
                self.assertNotIn("approved", report["summary"])

    def test_market_context_preserves_percentage_points_and_does_not_infer_correlation(self):
        replay = self.process()
        market = dict(replay.market_data, exposure_pct=23.5, liquidity="deep", trend="bullish", volatility="normal")
        report = build_decision_report(replace(replay, market_data=market))
        self.assertEqual(23.5, report["risk"]["exposure_pct"])
        self.assertEqual("deep", report["liquidity"])
        self.assertEqual("normal", report["volatility"])
        self.assertEqual("bullish", report["trend"])
        self.assertNotIn("correlation", report["summary"])
