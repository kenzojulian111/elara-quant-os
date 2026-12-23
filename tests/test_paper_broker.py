import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from trading_core.data_contracts import MarketState
from trading_core.execution.paper_broker import InMemoryPaperBroker, PaperBroker


BTC = "BTC/USDT"
ETH = "ETH/USDT"


def candle(minute, *, symbol=BTC, price=100, volume=10, low=None, high=None, close=None):
    return MarketState(
        ts=datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=minute),
        symbol=symbol,
        open=price,
        high=price + 1 if high is None else high,
        low=price - 1 if low is None else low,
        close=price if close is None else close,
        volume=volume,
    )


class PaperBrokerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "account.json"
        self.broker = PaperBroker(self.path)

    def test_only_subsequent_bars_can_fill_and_replay_cannot_reuse_volume(self):
        broker = self.broker
        broker.on_market(candle(0))
        self.assertEqual("open", broker.submit_limit("a", BTC, "buy", 2, 100)["status"])
        self.assertEqual([], broker.on_market(candle(0)))
        self.assertEqual([], broker.on_market(candle(1, volume=0)))
        self.assertEqual([], broker.on_market(candle(2, price=102)))
        trade = broker.on_market(candle(3, price=101))[0]
        self.assertEqual(100, trade["price"])
        self.assertEqual(1, trade["amount"])
        self.assertEqual("partially_filled", trade["status"])
        previous = broker.snapshot()
        restarted = PaperBroker(self.path)
        self.assertEqual([], restarted.on_market(candle(3, price=101)))
        self.assertEqual(previous["orders"]["a"], restarted.submit_limit("a", BTC, "buy", 2, 100))
        with self.assertRaises(ValueError):
            restarted.submit_limit("a", BTC, "buy", 2, 101)
        with self.assertRaises(ValueError):
            restarted.on_market(candle(3, price=100))
        with self.assertRaises(ValueError):
            restarted.on_market(candle(2, price=102))
        self.assertEqual(previous, restarted.snapshot())
        self.assertEqual("filled", restarted.on_market(candle(4))[0]["status"])
        self.assertEqual(2, restarted.snapshot()["positions"][BTC]["amount"])

    def test_backtest_matches_durable_account_through_partial_fill_and_exit(self):
        memory = InMemoryPaperBroker()
        for broker in (memory, self.broker):
            broker.on_market(candle(0))
            broker.submit_limit("entry", BTC, "buy", 2, 100)
            broker.on_market(candle(1))
        memory.prune_closed_orders()
        self.assertEqual(self.broker.snapshot(), memory.snapshot())
        for broker in (memory, self.broker):
            broker.on_market(candle(2))
            broker.submit_exit("exit", BTC, 101)
            broker.on_market(candle(3, price=104, volume=50))
        self.assertEqual(self.broker.snapshot(), memory.snapshot())
        memory.prune_closed_orders()
        self.assertEqual({}, memory.snapshot()["orders"])

    def test_fifo_volume_is_shared_and_cancellation_releases_reservations(self):
        broker = self.broker
        broker.submit_limit("z", BTC, "buy", 0.75, 100)
        broker.submit_limit("a", BTC, "buy", 1, 100)
        broker.submit_limit("b", ETH, "buy", 1, 100)
        self.assertAlmostEqual(724.725, broker.snapshot()["available_cash"])
        fills = broker.on_market(candle(1))
        self.assertEqual([("z", 0.75), ("a", 0.25)], [(f["execution_id"], f["amount"]) for f in fills])
        self.assertEqual("filled", broker.cancel("z")["status"])
        self.assertEqual("cancelled", broker.cancel("a")["status"])
        self.assertEqual(["b"], [o["execution_id"] for o in broker.cancel_all()])
        self.assertEqual([], broker.cancel_all())
        self.assertAlmostEqual(899.9, broker.snapshot()["available_cash"])
        self.assertEqual([], broker.on_market(candle(2)))
        self.assertEqual([], broker.on_market(candle(2, symbol=ETH)))

    def test_slippage_fee_and_net_pnl(self):
        broker = PaperBroker(self.path, fee_bps=100, slippage_bps=100)
        broker.submit_limit("entry", BTC, "buy", 1, 105)
        self.assertEqual(101, broker.on_market(candle(1))[0]["price"])
        status = broker.snapshot()
        self.assertAlmostEqual(897.99, status["cash"])
        self.assertAlmostEqual(-2.01, status["unrealized_pnl"])
        self.assertEqual(0, status["realized_pnl"])
        broker.submit_limit("exit", BTC, "sell", 1, 115)
        trade = broker.on_market(candle(2, price=120, low=117))[0]
        self.assertAlmostEqual(118.8, trade["price"])
        self.assertAlmostEqual(15.602, trade["realized_pnl"])
        status = broker.snapshot()
        self.assertEqual({}, status["positions"])
        self.assertAlmostEqual(2.198, status["fees"])
        self.assertAlmostEqual(1015.602, status["cash"])
        self.assertAlmostEqual(status["cash"], status["equity"])
        self.assertAlmostEqual(status["equity"], status["peak_equity"])
        self.assertAlmostEqual(0, status["unrealized_pnl"])

    def test_weighted_average_cost_and_partial_sale_at_limit(self):
        broker = PaperBroker(self.path, fee_bps=0, slippage_bps=0)
        broker.submit_limit("entry", BTC, "buy", 2, 100)
        broker.on_market(candle(1, price=90))
        broker.on_market(candle(2, price=100))
        self.assertEqual(95, broker.snapshot()["positions"][BTC]["avg_price"])
        broker.submit_limit("exit", BTC, "sell", 2, 111)
        self.assertEqual([], broker.on_market(candle(3, price=109)))
        trade = broker.on_market(candle(4, price=110))[0]
        self.assertEqual(111, trade["price"])
        self.assertEqual(16, trade["realized_pnl"])
        self.assertEqual(95, broker.snapshot()["positions"][BTC]["cost"])
        self.assertEqual(15, broker.snapshot()["unrealized_pnl"])
        broker.on_market(candle(5, price=99))
        self.assertEqual(1031, broker.snapshot()["peak_equity"])
        self.assertEqual(1020, broker.snapshot()["equity"])

    def test_orders_cannot_overcommit_cash_or_inventory(self):
        broker = self.broker
        with self.assertRaises(ValueError):
            broker.submit_limit("expensive", BTC, "buy", 10, 100)
        broker.submit_limit("open", BTC, "buy", 9, 100)
        with self.assertRaises(ValueError):
            broker.submit_limit("overlap", ETH, "buy", 1, 100)
        with self.assertRaises(ValueError):
            broker.submit_limit("short", BTC, "sell", 1, 100)
        broker.on_market(candle(1))
        broker.submit_limit("exit", BTC, "sell", 1, 100)
        with self.assertRaises(ValueError):
            broker.submit_limit("again", BTC, "sell", 1, 100)

    def test_strategy_exit_closes_exact_partial_entry_only_on_future_matching_bars(self):
        broker = self.broker
        broker.submit_limit("entry", BTC, "buy", 2, 100)
        broker.submit_limit("other", ETH, "buy", 1, 100)
        broker.on_market(candle(1, volume="1.00000000000000011"))
        order = broker.submit_exit("close", BTC, 101)
        self.assertEqual("sell", order["side"])
        self.assertEqual("open", order["status"])
        pending = broker.snapshot()["orders"]
        self.assertEqual("cancelled", pending["entry"]["status"])
        self.assertEqual("open", pending["other"]["status"])
        with self.assertRaises(ValueError):
            broker.submit_exit("second", BTC, 101)
        with self.assertRaises(ValueError):
            broker.submit_limit("late", BTC, "buy", 1, 100)
        self.assertEqual([], broker.on_market(candle(2, price=99)))
        self.assertEqual("partially_filled", broker.on_market(candle(3, volume=0.5))[0]["status"])
        self.assertEqual("partially_filled", broker.submit_exit("close", BTC, 101)["status"])
        self.assertEqual("filled", broker.on_market(candle(4))[0]["status"])
        self.assertEqual({}, broker.snapshot()["positions"])
        self.assertEqual("filled", PaperBroker(self.path).submit_exit("close", BTC, 101)["status"])

    def test_strategy_exit_cannot_oversell_an_existing_sell_or_empty_position(self):
        broker = self.broker
        with self.assertRaises(ValueError):
            broker.submit_exit("exit", BTC, 102)
        broker.submit_limit("entry", BTC, "buy", 2, 100)
        broker.on_market(candle(1))
        broker.submit_limit("manual", BTC, "sell", 0.5, 105)
        previous = broker.snapshot()
        with self.assertRaises(ValueError):
            broker.submit_exit("exit", BTC, 102)
        self.assertEqual(previous, broker.snapshot())

    def test_gap_stop_precedes_target_cancels_entry_and_remains_active(self):
        broker = self.broker
        broker.submit_limit("entry", BTC, "buy", 3, 100, stop_loss=95, take_profit=110)
        broker.on_market(candle(1, low=90, high=120))
        trade = broker.on_market(candle(2, price=91, high=120, volume=5))[0]
        self.assertEqual("stop_loss", trade["reason"])
        self.assertAlmostEqual(90.9545, trade["price"])
        self.assertEqual(0.5, trade["amount"])
        self.assertEqual("cancelled", broker.snapshot()["orders"]["entry"]["status"])
        with self.assertRaises(ValueError):
            broker.submit_limit("late", BTC, "buy", 1, 99)
        remaining = PaperBroker(self.path).on_market(candle(3, price=99))[0]
        self.assertEqual("stop_loss", remaining["reason"])
        self.assertEqual("filled", remaining["status"])
        self.assertEqual({}, broker.snapshot()["positions"])

    def test_take_profit_limit_cancels_pending_entry(self):
        broker = self.broker
        broker.submit_limit("entry", BTC, "buy", 3, 100, stop_loss=95, take_profit=110)
        broker.on_market(candle(1))
        trade = broker.on_market(candle(2, high=112))[0]
        self.assertEqual("take_profit", trade["reason"])
        self.assertEqual(110, trade["price"])
        self.assertEqual("cancelled", broker.snapshot()["orders"]["entry"]["status"])
        self.assertEqual({}, broker.snapshot()["positions"])

    def test_flatten_marks_all_positions_cancels_orders_and_does_not_replay(self):
        broker = self.broker
        for symbol in (BTC, ETH):
            broker.submit_limit(symbol, symbol, "buy", 2, 100)
            broker.on_market(candle(1, symbol=symbol, close=101))
        fills = broker.flatten("exit")
        self.assertEqual([BTC, ETH], [f["symbol"] for f in fills])
        self.assertAlmostEqual(100.9495, fills[0]["price"])
        status = broker.snapshot()
        self.assertEqual({}, status["positions"])
        self.assertAlmostEqual(status["cash"], status["initial_cash"] + status["realized_pnl"])
        self.assertEqual({"cancelled"}, {o["status"] for o in status["orders"].values()})
        broker.submit_limit("new", BTC, "buy", 1, 100)
        broker.on_market(candle(2))
        previous = broker.snapshot()
        self.assertEqual(fills, PaperBroker(self.path).flatten("exit"))
        self.assertEqual(previous, broker.snapshot())

    def test_invalid_inputs_and_corrupt_state_fail_closed(self):
        for value in (-1, 0, float("nan"), float("inf"), None):
            with self.assertRaises(ValueError):
                self.broker.submit_limit("bad", BTC, "buy", value, 100)
            with self.assertRaises(ValueError):
                self.broker.on_market(candle(1, low=value if value is not None else 200))
        with self.assertRaises(ValueError):
            PaperBroker(self.path, participation_rate=1.1)
        with self.assertRaises(ValueError):
            self.broker.submit_limit("bad", BTC, "buy", 1, 100, stop_loss=101)
        self.path.write_text("{", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.broker.submit_limit("bad", BTC, "buy", 1, 100)
        self.assertEqual("{", self.path.read_text(encoding="utf-8"))

    def test_failed_checkpoint_preserves_last_state(self):
        self.broker.submit_limit("first", BTC, "buy", 1, 100)
        previous = self.path.read_bytes()
        with patch("trading_core.execution.paper_broker.os.replace", side_effect=OSError("disk error")):
            with self.assertRaises(OSError):
                self.broker.on_market(candle(1))
        self.assertEqual(previous, self.path.read_bytes())
        self.assertEqual([], list(self.path.parent.glob("*.part")))
        self.assertEqual(1, len(self.broker.on_market(candle(1))))

    def test_simultaneous_workers_cannot_double_spend(self):
        def submit(order_id):
            try:
                PaperBroker(self.path).submit_limit(order_id, BTC, "buy", 6, 100)
                return True
            except ValueError:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(1, sum(pool.map(submit, ("a", "b"))))
        self.assertEqual(1, len(self.broker.snapshot()["orders"]))
