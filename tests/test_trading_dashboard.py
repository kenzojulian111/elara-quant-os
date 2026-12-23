import json
import math
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from flask_jwt_extended import create_access_token

from config.settings import Config
from database.database_manager import DatabaseManager
from runtime.interfaces.web_factory import create_web_app
from skills.advanced.trading.paper_session import PaperSession
from trading_core.coordination.event_ledger import EventLedger
from trading_core.coordination.paper_audit import PaperAuditRepository
from trading_core.data_contracts import MarketState
from trading_core.orchestration.paper_pipeline import PaperPipelineConfig
from trading_core.orchestration.paper_runner import PaperTradingRunner


def bar(i):
    ts = datetime(2025, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=i)
    price = 100 + 0.2 * i + math.sin(i) * 1.4
    return MarketState(ts, "BTC/USDT", price - 0.1, price + 0.5, price - 0.5, price, 20)


class TradingDashboardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cfg = dict(
            SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
            WEB_SECURITY_HEADERS=False,
            JWT_SECRET_KEY="dashboard-unit-test-key-32-bytes-long",
            WEB_CSRF_PROTECT=False,
            TRADING_MODE="paper",
            ALLOW_GUEST_DASHBOARD=False,
            TRADING_STATUS_FILE_FALLBACK_ENABLED=True,
        )
        cls.enterClassContext(patch.multiple(Config, **cfg))
        cls.enterClassContext(patch("runtime.interfaces.web_factory.get_redis", return_value=None))
        cls.db = DatabaseManager()
        cls.addClassCleanup(cls.db.shutdown)
        cls.app, _ = create_web_app(SimpleNamespace(skill_manager=None), cls.db)
        cls.app.testing = True
        with cls.app.app_context():
            cls.headers = {"Authorization": "Bearer " + create_access_token(identity="operator")}

    def setUp(self):
        self.client = self.app.test_client()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.account = root / "paper.json"
        self.ledger = root / "ledger.jsonl"
        self.status = root / "status.json"
        self.enterContext(
            patch.multiple(
                Config,
                PAPER_ACCOUNT_PATH=str(self.account),
                PAPER_LEDGER_PATH=str(self.ledger),
                TRADING_STATUS_PATH=str(self.status),
            )
        )
        self.runner = PaperTradingRunner.with_trend_strategy(
            config=PaperPipelineConfig(
                paper_state_path=str(self.account),
                ledger_path=str(self.ledger),
                historical_replay=True,
            )
        )

    def get(self, route="dashboard", status=200):
        response = self.client.get("/api/trading/" + route, headers=self.headers)
        self.assertEqual(status, response.status_code, response.get_data(as_text=True))
        return response.get_json()

    def test_empty_snapshot_requires_auth_and_never_invents_equity(self):
        self.assertEqual(401, self.client.get("/api/trading/dashboard").status_code)
        view = self.get()
        self.assertEqual("paper", view["mode"])
        self.assertTrue(view["health"]["stale"])
        self.assertIsNone(view["account"])
        self.assertIsNone(view["integrity_ok"])
        self.assertFalse(self.account.exists())
        self.assertFalse(self.ledger.exists())
        with patch.object(self.db, "get_recent_trades") as db_read:
            self.assertEqual([], self.get("decisions")["items"])
            db_read.assert_not_called()
        self.get("decisions/missing/replay", 404)

    def test_real_replay_matches_account_and_decision_receipt(self):
        report = self.runner.run(bar(i) for i in range(40))
        self.assertTrue(report.ok)
        self.status.write_text(
            json.dumps(
                dict(
                    ts=datetime.now(timezone.utc).isoformat(),
                    is_running=True,
                    ready=True,
                    mode="paper",
                    paper_feed="csv",
                    control_state="active",
                )
            )
        )
        view = self.get()
        self.assertTrue(view["integrity_ok"])
        self.assertEqual("running", view["health"]["trader"])
        self.assertFalse(view["health"]["blocked"])
        self.assertEqual("simulated", view["health"]["exchange"])
        self.assertEqual(40, len(view["history"]))
        self.assertEqual(bar(39).close, view["history"][-1]["close"])
        self.assertEqual(view["history"][-1]["equity"], view["account"]["equity"])
        self.assertEqual(20, len(view["decisions"]))
        self.assertEqual(bar(39).ts.isoformat(), view["decisions"][0]["market_timestamp"])
        self.assertEqual(view["decisions"][:3], self.get("decisions?limit=3")["items"])
        self.assertAlmostEqual(view["account"]["realized_pnl"], view["strategies"][0]["realized_pnl"])
        self.assertAlmostEqual(view["account"]["fees"], view["strategies"][0]["fees"])
        self.assertEqual(len(report.fills), view["strategies"][0]["fills"])
        receipt = report.receipts[0]
        replay = self.get(f"decisions/{receipt.trace_id}/replay")
        self.assertEqual("approved", replay["report"]["outcome"])
        self.assertEqual(receipt.execution_id, replay["report"]["execution_id"])
        self.assertEqual("paper_filled", replay["execution"]["status"])
        self.assertTrue(replay["report"]["summary"])

    def test_pending_partial_fill_flatten_and_retry(self):
        pipeline = self.runner.pipeline
        pipeline.config.strategy_enabled = False
        session = PaperSession(self.runner, "csv")
        session.submit_limit(dict(symbol="BTC/USDT", side="buy", price=104, amount=3, execution_id="order"))
        self.runner.process_market(bar(0))
        view = self.get()
        self.assertEqual(1, view["pending_orders"][0]["remaining"])
        self.assertEqual(2, view["positions"][0]["amount"])
        self.assertAlmostEqual(20, view["account"]["exposure_pct"], delta=0.1)
        self.assertEqual("manual", view["strategies"][0]["strategy_id"])
        for _ in range(2):
            session.flatten({"execution_id": "exit"})
        after = self.get()
        self.assertEqual([], after["pending_orders"])
        self.assertEqual([], after["positions"])
        self.assertEqual(1, len(after["history"]))
        self.assertEqual(2, after["strategies"][0]["fills"])
        self.assertEqual(after["account"]["equity"], after["history"][-1]["equity"])

    def test_cache_invalidates_on_change_and_damaged_ledger_hides_audit(self):
        self.runner.process_market(bar(0))
        with patch.object(
            PaperAuditRepository, "summary", autospec=True, side_effect=PaperAuditRepository.summary
        ) as read:
            first = self.get()
            self.get("decisions")
            self.assertEqual(1, read.call_count)
            self.runner.process_market(bar(1))
            self.assertEqual(2, len(self.get()["history"]))
            self.assertEqual(2, read.call_count)
        with self.ledger.open("ab") as stream:
            stream.write(b"{invalid json")
        broken = self.get()
        self.assertFalse(broken["integrity_ok"])
        self.assertEqual([], broken["decisions"])
        self.assertEqual([], broken["history"])
        self.get("decisions", 409)
        self.get("decisions/" + first["decisions"][0]["trace_id"] + "/replay", 409)

    def test_no_cross_mode_fallback(self):
        self.runner.process_market(bar(0))
        with patch.object(Config, "TRADING_MODE", "live"):
            view = self.get()
            self.assertEqual("live", view["mode"])
            self.assertIsNone(view["account"])
            self.assertEqual([], view["decisions"])
            self.get("decisions/missing/replay", 404)
        self.status.write_text(json.dumps(dict(mode="live", ts=datetime.now(timezone.utc).isoformat())))
        self.assertEqual("unknown", self.get()["mode"])
        self.assertIsNone(self.get()["account"])

    def test_bad_account_and_noncontiguous_sequence(self):
        self.account.write_text("{")
        self.get(status=503)
        self.ledger.write_text(json.dumps({"schema_version": 1, "sequence": 2, "payload": {}}))
        ledger = EventLedger(str(self.ledger), read_only=True)
        self.assertEqual((False, "sequence_mismatch:1"), ledger.verify_hash_chain())
        with self.assertRaises(RuntimeError):
            ledger.append("paper_mark", {})
