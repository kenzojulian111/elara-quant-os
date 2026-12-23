import asyncio
import csv
import json
import math
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from config.settings import Config
from skills.advanced.trading.bot import TradingBot
from skills.advanced.trading.config import TradingConfig
from skills.advanced.trading.daemon_runner import _collect_trading_config_errors, _run_ready_trader
from trading_core.coordination.paper_audit import PaperAuditRepository
from trading_core.data_contracts import MarketState
from trading_core.market.replay_engine import CSVReplayEngine
from trading_core.orchestration.paper_runner import PaperMarketDataValidator


def bar(i):
    close = 100 + i * 0.2 + math.sin(i) * 1.4
    ts = datetime(2025, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=i)
    return MarketState(ts, "BTC/USDT", close - 0.1, close + 0.5, close - 0.5, close, 20)


class PaperDaemonTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.status = root / "trader.json"
        self.source = root / "bars.csv"
        self.cfg = TradingConfig()
        self.cfg.MODE = "paper"
        self.cfg.BASE_DIR = str(root)
        self.cfg.PAPER_SYMBOL = "BTC/USDT"
        self.cfg.PAPER_FEED = "csv"
        self.cfg.PAPER_CSV_PATH = str(self.source)
        self.cfg.PAPER_ACCOUNT_PATH = "paper.json"
        self.cfg.PAPER_LEDGER_PATH = "ledger.jsonl"
        self.cfg.PAPER_STRATEGY_ENABLED = True
        self.cfg.INITIAL_CAPITAL = 1000
        self.cfg.PAPER_MAX_GAP_SEC = 900
        for key in ("RUNTIME_EVENT_STORE_ENABLED", "TRADING_IPC_ENABLED", "TRADER_REQUIRE_CORE_HEARTBEAT"):
            self.enterContext(patch.object(Config, key, False, create=True))
        self.enterContext(patch("skills.advanced.trading.daemon_runner._pop_commands", return_value=[]))
        self.client = self.enterContext(patch("skills.advanced.trading.exchange.ExchangeConnector._new_client"))
        self.bot = TradingBot(self.cfg, None, status_path=str(self.status))

    def write_csv(self, count):
        with self.source.open("w", newline="") as fd:
            writer = csv.writer(fd)
            writer.writerow(["timestamp", "open", "high", "low", "close", "volume"])
            for i in range(count):
                state = bar(i)
                writer.writerow([state.ts.isoformat(), state.open, state.high, state.low, state.close, state.volume])

    async def run_daemon(self):
        self.assertTrue(await self.bot.setup())
        await asyncio.wait_for(_run_ready_trader(self.bot, self.cfg, str(self.status), None, None, "test:"), 30)

    async def test_real_strategy_to_broker_and_audit(self):
        self.write_csv(40)
        await self.run_daemon()
        self.client.assert_not_called()
        pipeline = self.bot.paper.pipeline
        records = list(pipeline.ledger.read())
        self.assertTrue(pipeline.ledger.verify_hash_chain()[0])
        fills = [r["payload"] for r in records if r["event_type"] == "paper_fill"]
        self.assertIn("buy", [f["side"] for f in fills])
        self.assertIn("sell", [f["side"] for f in fills])
        first = next(r for r in records if r["event_type"] == "execution")
        replay = PaperAuditRepository(pipeline.ledger).replay(first["trace_id"])
        self.assertTrue(replay.governance["approved"])
        self.assertTrue(replay.risk["approved"])
        self.assertEqual(first["payload"]["status"], "paper_open")
        self.assertEqual(replay.execution["status"], "paper_filled")
        self.assertEqual(replay.execution["fills"][0], fills[0])
        self.assertGreater(fills[0]["timestamp"], replay.market_data["timestamp"])
        status = json.loads(self.status.read_text())
        self.assertFalse(status["is_running"])
        self.assertAlmostEqual(status["fees"], sum(f["fee"] for f in fills))
        self.assertAlmostEqual(status["equity"], 1000 + status["realized_pnl"] + status["unrealized_pnl"])

    async def test_block_prevents_strategy_orders_and_persists_after_shutdown(self):
        self.write_csv(30)
        self.assertTrue(await self.bot.process_command("block"))
        await self.run_daemon()
        self.assertFalse(self.bot.paper.pipeline.broker.snapshot()["orders"])
        self.assertEqual(json.loads(self.status.read_text())["control_state"], "blocked")

    async def test_restart_recovers_resting_order_and_rejects_prior_candle(self):
        self.cfg.PAPER_STRATEGY_ENABLED = False
        self.assertTrue(await self.bot.setup())
        await self.bot.process_market(bar(0))
        order = dict(cmd="limit_order", symbol="BTC/USDT", side="buy", price=110, amount=1, execution_id="resting")
        self.assertTrue(await self.bot.process_command(order))
        await self.bot.shutdown()
        other = TradingBot(self.cfg, None, status_path=str(self.status))
        self.assertTrue(await other.setup())
        with self.assertRaisesRegex(ValueError, "not_monotonic"):
            await other.process_market(bar(0))
        self.assertEqual(other.paper.metrics()["pending_orders"], 1)
        self.assertEqual(len((await other.process_market(bar(1)))["fills"]), 1)
        self.assertEqual(other.paper.metrics()["open_positions"], 1)
        await other.shutdown()

    async def test_invalid_feed_stops_and_blocks_workers(self):
        self.write_csv(1)
        with self.source.open("a") as fd:
            print("2025-01-01T00:01:00Z,100,101,99,nan,50", file=fd)
        with self.assertRaisesRegex(ValueError, "market_value_non_finite"):
            await self.run_daemon()
        status = json.loads(self.status.read_text())
        self.assertEqual(status["control_state"], "blocked")
        self.assertFalse(status["ready"])
        self.client.assert_not_called()

    def test_live_mode_cannot_use_replay(self):
        self.write_csv(1)
        self.cfg.MODE = "live"
        self.assertIn("PAPER_FEED requires paper mode", _collect_trading_config_errors(self.cfg))

    def test_bad_timestamp_and_zero_prices_cannot_be_synthesized(self):
        self.source.write_text("timestamp,open,high,low,close,volume\nbad,100,110,90,100,30\n")
        with self.assertRaisesRegex(ValueError, "CSV line 2"):
            list(CSVReplayEngine(str(self.source), "BTC/USDT", strict=True))
        invalid = MarketState(bar(0).ts, "BTC/USDT", 0, 110, 90, 100, 20)
        self.assertEqual(PaperMarketDataValidator().validate(invalid), "market_ohlcv_invalid")
