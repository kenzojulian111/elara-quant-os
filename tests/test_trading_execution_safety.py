import asyncio
import json
import tempfile
import time
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from config.settings import Config
from skills.advanced.trading.bot import TradingBot
from skills.advanced.trading.config import TradingConfig
from trading_core.data_contracts import MarketState


class ExecutionSafetyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="elara_safety_")
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "status.json"
        self.enterContext(patch.object(Config, "RUNTIME_EVENT_STORE_ENABLED", False, create=True))
        self.cfg = TradingConfig()
        self.cfg.BASE_DIR = directory.name
        self.cfg.MODE = "live"
        self.cfg.API_KEY = self.cfg.API_SECRET = "fixture"
        self.db = Mock()
        self.db.get_runtime_settings.return_value = {}
        self.db.get_trading_metrics.return_value = {}
        self.db.get_trades_with_open_exchange_orders.return_value = []
        self.db.claim_trade_execution.return_value = True
        self.db.create_new_trade.return_value = 1
        self.exchange = Mock()
        self.exchange.markets = {"BTC/USDT": {
            "spot": True, "active": True,
            "precision": {"price": 0.25, "amount": 0.001}, "limits": {"cost": {"min": 1}},
        }}
        self.exchange.is_tick_precision.return_value = True
        self.exchange.amount_to_precision.side_effect = lambda symbol, qty: qty.quantize(Decimal("0.001"))
        self.exchange.load_markets = AsyncMock(return_value=self.exchange.markets)
        self.exchange.fetch_balance = AsyncMock(return_value={"free": {"USDT": 1000}})
        self.exchange.close = AsyncMock()
        self.exchange.create_limit_order = AsyncMock(return_value={"id": "123", "status": "open", "filled": 0})
        self.factory = self.enterContext(patch("skills.advanced.trading.exchange.ExchangeConnector._new_client",
                                               return_value=self.exchange))
        self.bot = TradingBot(self.cfg, self.db, status_path=self.path)
        self.order = dict(cmd="limit_order", symbol="BTC/USDT", side="buy", amount="0.25", price="100.13")

    async def test_requires_ready_authenticated_client_and_closes_on_failure(self):
        self.assertFalse(await self.bot.process_command(self.order))
        self.exchange.fetch_balance.side_effect = RuntimeError("provider-specific failure")
        self.assertFalse(await self.bot.setup())
        self.assertIsNone(self.bot.connector.async_exchange)
        self.assertNotIn("provider-specific", self.bot.last_setup_error)
        self.exchange.close.assert_awaited_once()
        self.exchange.create_limit_order.assert_not_awaited()

    async def test_rotation_only_when_changed_and_recovery(self):
        self.assertTrue(await self.bot.setup())
        self.db.get_runtime_settings.return_value = {"api_key": "changed", "api_secret": "changed"}
        self.bot._refresh_runtime_settings()
        self.exchange.fetch_balance.side_effect = TimeoutError()
        self.assertFalse(await self.bot._maybe_reload_exchange_credentials())
        self.assertFalse(await self.bot.process_command(self.order))
        self.assertIsNone(self.bot.connector.async_exchange)
        self.exchange.fetch_balance.side_effect = None
        self.assertTrue(await self.bot._maybe_reload_exchange_credentials())
        self.bot._refresh_runtime_settings()
        self.assertFalse(await self.bot._maybe_reload_exchange_credentials())
        self.assertEqual(self.factory.call_count, 3)
        await self.bot.shutdown()
        self.assertIsNone(self.bot.connector.async_exchange)
        self.assertEqual(self.exchange.close.await_count, 3)

    async def test_invalid_order_never_reaches_exchange(self):
        self.assertTrue(await self.bot.setup())
        for invalid in ({"amount": "NaN"}, {"price": "Infinity"}, {"side": "long"}, {"amount": "1e99999999"},
                        {"price": "0.09"}, {"amount": "0.0001"}, {"amount": "0.001"}, {"symbol": "MISSING"}):
            self.assertFalse(await self.bot.process_command({**self.order, **invalid}), invalid)
        self.exchange.markets["BTC/USDT"]["active"] = False
        self.assertFalse(await self.bot.process_command(self.order))
        self.exchange.create_limit_order.assert_not_awaited()
        self.db.create_new_trade.assert_not_called()

    async def test_limit_order_rounding_and_journal_idempotency(self):
        self.assertTrue(await self.bot.setup())
        outcomes = await asyncio.gather(*(self.bot.process_command(self.order) for _ in range(3)))
        self.assertEqual(outcomes, [True, True, True])
        self.exchange.create_limit_order.assert_awaited_once()
        args, kwargs = self.exchange.create_limit_order.await_args
        self.assertEqual(args[3], Decimal("100.00"))
        self.assertEqual(kwargs["params"]["clientOrderId"], self.db.claim_trade_execution.call_args.kwargs["client_order_id"])
        trade = self.db.create_new_trade.call_args.args[0]
        self.assertEqual(trade["status"], "PENDING")
        self.assertEqual(trade["current_size"], 0)
        self.assertTrue(await self.bot.process_command(dict(self.order, side="sell")))
        self.assertEqual(self.exchange.create_limit_order.await_args.args[3], Decimal("100.25"))

    async def test_manual_block_survives_watchdog_and_restart(self):
        self.assertTrue(await self.bot.setup())
        for _ in range(2):
            self.assertTrue(await self.bot.process_command("block"))
            self.assertTrue(await self.bot.process_command("resume"))
        self.assertTrue(await self.bot.process_watchdog_command({"cmd": "block", "reason": "core_heartbeat_missing"}))
        self.assertTrue(await self.bot.process_command({"cmd": "stop", "reason": "core_heartbeat_manual"}))
        self.assertFalse(await self.bot.process_watchdog_command({"cmd": "resume"}))
        self.assertFalse(await self.bot.process_command(self.order))
        await self.bot.shutdown()
        other = TradingBot(self.cfg, self.db, status_path=self.path)
        self.assertTrue(await other.setup())
        self.assertFalse(await other.process_command(dict(self.order, execution_id="after-restart")))
        self.exchange.create_limit_order.assert_not_awaited()
        self.assertTrue(await other.process_command("resume"))
        self.assertTrue(await other.process_command(dict(self.order, execution_id="after-resume")))
        self.exchange.create_limit_order.assert_awaited_once()

    async def test_missing_order_id_and_timeout_block_retries(self):
        self.assertTrue(await self.bot.setup())
        self.exchange.create_limit_order.side_effect = [TimeoutError(), {"status": "open"}]
        for case in ("timeout", "missing-id"):
            self.assertFalse(await self.bot.process_command(dict(self.order, execution_id=case)))
            self.assertEqual(self.bot._control_state, "blocked")
            self.assertFalse(await self.bot.process_command(dict(self.order, execution_id=case)))
            self.assertEqual(self.db.mark_trade_execution_status.call_args.args[1], "unknown")
            self.assertTrue(await self.bot.process_command("resume"))
        self.assertEqual(self.exchange.create_limit_order.await_count, 2)
        self.db.create_new_trade.assert_not_called()

    async def test_old_resume_or_delayed_order_cannot_cross_control_boundary(self):
        self.assertTrue(await self.bot.setup())
        stale = time.time() - 10
        self.assertTrue(await self.bot.process_command("stop"))
        self.assertFalse(await self.bot.process_command({"cmd": "resume", "ts": stale}))
        self.assertEqual(self.bot._control_state, "blocked")
        self.assertTrue(await self.bot.process_command("resume"))
        self.assertFalse(await self.bot.process_command(dict(self.order, ts=stale)))
        self.exchange.create_limit_order.assert_not_awaited()

    async def test_cancelled_exchange_call_latches_block_and_propagates_cancellation(self):
        self.assertTrue(await self.bot.setup())
        self.exchange.create_limit_order.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.bot.process_command(self.order)
        self.assertEqual(self.bot._control_state, "blocked")
        self.assertEqual(self.db.mark_trade_execution_status.call_args.args[1], "unknown")

    async def test_bad_control_latch_requires_explicit_resume(self):
        Path(f"{self.path}.control.json").write_text("{", encoding="utf-8")
        self.assertTrue(await self.bot.setup())
        self.assertFalse(await self.bot.process_command(self.order))
        self.exchange.create_limit_order.assert_not_awaited()
        self.assertTrue(await self.bot.process_command("resume"))

    async def test_live_flatten_does_not_liquidate_unattributed_assets(self):
        self.assertTrue(await self.bot.setup())
        self.assertFalse(await self.bot.process_command("flatten"))
        self.assertEqual(self.bot._control_state, "blocked")
        self.assertEqual(json.loads(self.path.read_text())["setup_stage"], "flatten_failed")
        self.exchange.create_market_order.assert_not_called()
        self.exchange.create_limit_order.assert_not_called()

    async def test_paper_does_not_connect_even_if_config_is_mutated(self):
        self.cfg.MODE = "paper"
        paper = Mock()
        paper.metrics.return_value = {"equity": 1000, "cash": 1000, "open_positions": 0}
        paper.cancel_all.return_value = []
        bot = TradingBot(self.cfg, self.db, paper=paper)
        self.assertTrue(await bot.setup())
        self.cfg.MODE = "live"
        self.assertFalse(await bot.process_command(self.order))
        with self.assertRaises(RuntimeError):
            await bot.process_market(None)
        self.factory.assert_not_called()
        paper.submit_limit.assert_not_called()

    async def test_real_paper_fill_and_cancel_update_journal_and_daemon_snapshot(self):
        self.cfg.MODE = "paper"
        self.cfg.PAPER_STRATEGY_ENABLED = False
        self.cfg.PAPER_PARTICIPATION_RATE = 0.1
        bot = TradingBot(self.cfg, self.db, status_path=self.path)
        self.assertTrue(await bot.setup())
        self.assertTrue(await bot.process_command(dict(self.order, execution_id="manual")))
        self.assertEqual(self.db.mark_trade_execution_status.call_args.args, ("manual", "open"))
        state = MarketState(datetime(2026, 1, 1, tzinfo=timezone.utc), "BTC/USDT", 100, 102, 99, 101, 1)
        await bot.process_market(state)
        self.assertEqual(self.db.mark_trade_execution_status.call_args.args, ("manual", "partially_filled"))
        snapshot = json.loads(self.path.read_text())
        self.assertEqual(snapshot["open_positions"], 1)
        self.assertEqual(snapshot["pending_orders"], 1)
        self.assertGreater(snapshot["fees"], 0)
        self.assertTrue(await bot.process_command("stop"))
        self.assertEqual(self.db.mark_trade_execution_status.call_args.args, ("manual", "cancelled"))
        self.assertTrue(await bot.process_command("flatten"))
        snapshot = json.loads(self.path.read_text())
        self.assertEqual(snapshot["control_state"], "blocked")
        self.assertEqual(snapshot["open_positions"], 0)
        self.assertEqual(snapshot["pending_orders"], 0)
        self.assertGreater(snapshot["realized_pnl"], 0)
        self.factory.assert_not_called()

    async def test_order_sync_updates_actual_fills_with_real_database(self):
        from flask import Flask
        from database.database_manager import DatabaseManager
        from database.models import db

        app = Flask(__name__)
        app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///:memory:"
        db.init_app(app)
        with app.app_context():
            db.create_all()
        manager = DatabaseManager(app)
        self.bot.db_manager = manager
        self.assertTrue(await self.bot.setup())
        self.assertTrue(await self.bot.process_command(self.order))
        self.assertEqual(manager.get_open_positions(), [])
        self.exchange.fetch_order = AsyncMock(return_value={
            "id": "123", "status": "open", "filled": "0.05", "average": 98,
        })
        self.assertTrue(await self.bot._sync_open_orders_with_exchange(force=True))
        positions = manager.get_open_positions()
        self.assertEqual(len(positions), 1)
        self.assertEqual(positions[0]["current_size"], Decimal("0.05"))
        self.assertEqual(positions[0]["entry_price"], 98)
        self.exchange.fetch_order.return_value.update(status="canceled")
        self.assertTrue(await self.bot._sync_open_orders_with_exchange(force=True))
        self.assertEqual(manager.get_trades_with_open_exchange_orders(), [])
        self.assertEqual(manager.get_open_positions()[0]["current_size"], Decimal("0.05"))
        manager.shutdown()
