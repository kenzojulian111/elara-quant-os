import asyncio
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from config.settings import Config
from skills.advanced.trading import daemon_runner
from skills.advanced.trading.bot import TradingBot
from skills.advanced.trading.config import TradingConfig


class TradingAsyncIOTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.cfg = TradingConfig()
        self.cfg.BASE_DIR = directory
        self.cfg.MODE = "paper"
        self.cfg.PAPER_FEED = "off"
        self.path = Path(directory) / "status.json"
        self.db = Mock()
        self.redis = Mock()
        self.paper = Mock()
        self.db.get_runtime_settings.return_value = {}
        self.db.claim_trade_execution.return_value = True
        self.paper.metrics.return_value = {"equity": 1000, "open_positions": 0}
        self.paper.cancel_all.return_value = []
        self.paper.submit_limit.return_value = {"status": "open"}
        self.paper.process_market.return_value = {"fills": []}
        self.bot = TradingBot(self.cfg, self.db, status_path=self.path, redis_client=self.redis, paper=self.paper)
        self.order = dict(cmd="limit_order", symbol="BTC/USDT", side="buy", amount=1, price=100, execution_id="test")
        self.enterContext(patch.object(Config, "TRADING_STATUS_FILE_FALLBACK_ENABLED", True))
        self.enterContext(patch.object(Config, "RUNTIME_EVENT_STORE_ENABLED", False, create=True))

    async def test_paper_io_uses_workers_including_command_claims_and_publication(self):
        threads = []
        for method in (
            self.paper.metrics,
            self.paper.cancel_all,
            self.paper.submit_limit,
            self.paper.process_market,
            self.redis.set,
            self.db.get_runtime_settings,
            self.db.claim_trade_execution,
            self.db.mark_trade_execution_status,
        ):

            def record(*args, result=method.return_value, **kwargs):
                threads.append(threading.get_ident())
                return result

            method.side_effect = record

        def write(path, payload):
            threads.append(threading.get_ident())
            TradingBot._write_json_atomic(path, payload)

        self.bot._write_json_atomic = write
        self.assertTrue(await self.bot.setup())
        self.assertTrue(await self.bot.process_command(self.order))
        await self.bot.process_market(None)
        self.assertTrue(await self.bot.process_command("stop"))
        self.assertTrue(await self.bot.process_command("resume"))
        await self.bot.shutdown()
        self.assertNotIn(threading.get_ident(), threads)
        self.assertEqual("shutdown", json.loads(self.path.read_text())["setup_stage"])
        self.db.claim_trade_execution.assert_called_once()
        self.db.mark_trade_execution_status.assert_called_once()
        self.redis.set.assert_called()

    async def test_cancelled_submission_keeps_lock_until_worker_and_journal_finish(self):
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()
        actions = []

        def submit(command):
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(5):
                raise TimeoutError()
            actions.append("submitted")
            return {"status": "open"}

        self.paper.submit_limit.side_effect = submit
        self.db.mark_trade_execution_status.side_effect = lambda *a, **kw: actions.append("journaled")
        self.paper.cancel_all.side_effect = lambda: actions.append("cancelled") or []
        self.assertTrue(await self.bot.setup())
        submitting = asyncio.create_task(self.bot.process_command(self.order))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            submitting.cancel()
            stopping = asyncio.create_task(self.bot.process_command("stop"))
            await asyncio.sleep(0)
            submitting.cancel()
            await asyncio.sleep(0)
            self.assertFalse(submitting.done())
            self.paper.cancel_all.assert_not_called()
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await submitting
        self.assertTrue(await stopping)
        self.assertEqual(["submitted", "journaled", "cancelled"], actions)
        self.assertEqual("blocked", json.loads(self.path.read_text())["control_state"])

    async def test_cancelled_market_update_drains_fill_journal_before_shutdown(self):
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()

        def market(state, *, allow_entries):
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(5):
                raise TimeoutError()
            return {"fills": [{"execution_id": "test", "status": "filled", "reason": "limit"}]}

        self.paper.process_market.side_effect = market
        self.assertTrue(await self.bot.setup())
        replay = asyncio.create_task(self.bot.process_market(None))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            replay.cancel()
            closing = asyncio.create_task(self.bot.shutdown())
            await asyncio.sleep(0)
            self.assertFalse(replay.done())
            self.assertFalse(closing.done())
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await replay
        await closing
        self.assertEqual(("test", "filled"), self.db.mark_trade_execution_status.call_args.args)
        self.assertEqual("shutdown", json.loads(self.path.read_text())["setup_stage"])

    async def test_csv_replays_every_candle_without_per_candle_redis_writes(self):
        self.cfg.PAPER_FEED = "csv"
        self.cfg.PAPER_CSV_PATH = "feed.csv"
        (self.path.parent / "feed.csv").write_text(
            "timestamp,open,high,low,close,volume\n"
            + "".join(f"2025-01-01T00:{i:02}:00Z,101,103,100,102,10\n" for i in range(35))
        )
        self.assertTrue(await self.bot.setup())
        self.bot._status_interval_sec = 600
        live = asyncio.create_task(self.bot.run_live())
        try:
            await asyncio.sleep(0)
            await daemon_runner._run_paper_feed(asyncio.Event(), self.bot, self.cfg)
        finally:
            live.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await live
            await self.bot.shutdown()
        self.assertEqual(35, self.paper.process_market.call_count)
        self.assertLessEqual(self.redis.set.call_count, 4)
        self.assertEqual("shutdown", json.loads(self.redis.set.call_args.args[1])["setup_stage"])

    async def test_watchdog_reads_heartbeat_from_a_worker(self):
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        threads = []

        def read(*args):
            threads.append(threading.get_ident())
            loop.call_soon_threadsafe(stop.set)
            return 0

        with (
            patch.object(Config, "TRADER_REQUIRE_CORE_HEARTBEAT", True),
            patch.object(daemon_runner, "_read_core_heartbeat_epoch", side_effect=read),
        ):
            await asyncio.wait_for(daemon_runner._core_heartbeat_watchdog(stop, self.redis, "test:", "", self.bot), 3)
        self.assertEqual(len(threads), 1)
        self.assertNotIn(threading.get_ident(), threads)

    async def test_slow_redis_heartbeat_does_not_delay_stop_latch_or_overwrite_it(self):
        self.assertTrue(await self.bot.setup())
        loop = asyncio.get_running_loop()
        publishing, stopped, release = asyncio.Event(), asyncio.Event(), threading.Event()

        def publish(key, value):
            if json.loads(value)["setup_stage"] == "running":
                loop.call_soon_threadsafe(publishing.set)
                if not release.wait(5):
                    raise TimeoutError()

        def cancel_all():
            loop.call_soon_threadsafe(stopped.set)
            return []

        self.redis.set.side_effect = publish
        self.paper.cancel_all.side_effect = cancel_all
        live = asyncio.create_task(self.bot.run_live())
        try:
            await asyncio.wait_for(publishing.wait(), 3)
            block = asyncio.create_task(self.bot.process_command("stop"))
            await asyncio.wait_for(stopped.wait(), 3)
            self.assertEqual("blocked", self.bot._control_state)
        finally:
            release.set()
            live.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await live
        self.assertTrue(await block)
        self.assertEqual("blocked", json.loads(self.redis.set.call_args.args[1])["control_state"])

    async def test_live_order_sync_persists_off_loop_with_exchange_on_loop(self):
        threads = []

        def rows(limit):
            threads.append(threading.get_ident())
            return [dict(symbol="BTC/USDT", exchange_order_id="abc", trade_id=1)]

        self.db.get_trades_with_open_exchange_orders.side_effect = rows
        self.db.update_trade.side_effect = lambda *args: threads.append(threading.get_ident())
        self.db.log_trade_update.side_effect = lambda *args: threads.append(threading.get_ident())
        self.bot.connector.fetch_order = AsyncMock(return_value={"id": "abc", "status": "open"})
        self.assertTrue(await self.bot._sync_open_orders_with_exchange(force=True))
        self.bot.connector.fetch_order.assert_awaited_once()
        self.assertEqual(len(threads), 3)
        self.assertNotIn(threading.get_ident(), threads)
