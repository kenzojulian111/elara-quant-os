from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from flask import Flask
from sqlalchemy import event

from database.database_manager import DatabaseManager
from database.models import EquityLog, Trade, TradeUpdate, db
from skills.advanced.trading.Portfoliomanager import PortfolioManager


class TradingMetricsTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///:memory:"
        db.init_app(app)
        self.manager = DatabaseManager(app)
        self.addCleanup(self.manager.shutdown)
        self.enterContext(app.app_context())
        db.create_all()
        self.config = SimpleNamespace(
            TRADING_METRICS_EQUITY_HISTORY_LIMIT=3,
            TRADING_METRICS_LOOKBACK_DAYS=0,
            TRADING_BREAKEVEN_EPSILON="1e-9",
        )
        self.enterContext(patch("database.repositories.Config", self.config))
        self.now = datetime.now(timezone.utc).replace(tzinfo=None)

    def test_missing_equity_does_not_invent_starting_capital(self):
        empty = self.manager.get_trading_metrics()
        self.assertEqual(empty["equity"], Decimal(0))
        self.assertEqual(empty["cash"], Decimal(0))
        self.assertFalse(empty["equity_available"])
        self.assertFalse(empty["cash_available"])
        self.assertEqual(empty["trade_count"], 0)
        self.assertEqual(empty["open_positions"], 0)
        self.assertEqual(empty["equity_history"], [])

    def test_partial_closes_reconcile_with_trade_and_cash(self):
        pm = PortfolioManager(self.config, db_manager=self.manager)
        db.session.add(Trade(id=1, symbol="BTC/USDT", current_size=3, entry_price=100))
        db.session.commit()
        position = dict(trade_id=1, direction="LONG", current_size=3, entry_price=100)
        pm.open_positions.append(position)
        pm._close_position_by_part(position, 1, 108, self.now, "reduce")
        self.assertEqual(2, db.session.get(Trade, 1).current_size)
        pm._close_position_by_part(position, 2, 99, self.now, "exit")
        self.manager.log_equity(self.now, pm.current_equity, cash=pm.current_cash)
        result = self.manager.get_trading_metrics()
        self.assertEqual(6, result["total_net_pnl"])
        self.assertEqual(6, db.session.get(Trade, 1).pnl)
        self.assertEqual("exit", TradeUpdate.query.filter_by(close_price=99).one().message)
        self.assertEqual(1006, result["cash"])
        self.assertEqual(0, result["open_positions"])

    def test_positions_count_before_first_sale_and_zero_pnl_is_a_result(self):
        db.session.add(Trade(id=1, symbol="BTC/USDT", current_size=1, entry_price=99))
        db.session.commit()
        result = self.manager.get_trading_metrics()
        self.assertEqual(result["open_positions"], 1)
        self.assertEqual(result["trade_count"], 0)
        self.assertEqual(result["cash"], 0)
        db.session.add(TradeUpdate(trade_id=1, event_type="close_part", pnl=0))
        db.session.commit()
        updated = self.manager.get_trading_metrics()
        self.assertEqual(updated["trade_count"], 1)
        self.assertEqual(updated["break_even"], 1)
        self.assertEqual(updated["win_rate"], 0)

    def test_null_updates_do_not_create_returns_and_break_even_is_not_a_win(self):
        db.session.add_all(
            [
                Trade(id=i, symbol="BTC/USDT", status=status, current_size=size)
                for i, (status, size) in enumerate(
                    [
                        ("OPEN", 2),
                        ("CLOSED", 0),
                        ("CLOSED", 0),
                        ("CLOSED", 0),
                        ("PENDING", 0),
                        ("OPEN", 0),
                    ],
                    1,
                )
            ]
        )
        db.session.flush()
        db.session.add_all(
            [
                TradeUpdate(trade_id=1, event_type="order_sync"),
                TradeUpdate(trade_id=2, pnl=Decimal("5.20")),
                TradeUpdate(trade_id=2, pnl=Decimal("-3.10")),
                TradeUpdate(trade_id=3, pnl=Decimal("0.0000000001")),
                TradeUpdate(trade_id=4, pnl=Decimal("-1.10")),
                TradeUpdate(trade_id=5, event_type="order_submitted"),
            ]
        )
        db.session.commit()
        result = self.manager.get_trading_metrics()
        self.assertEqual(result["open_positions"], 1)
        self.assertEqual(result["trade_count"], 3)
        self.assertEqual(result["total_net_pnl"], Decimal("1.0000000001"))
        self.assertEqual((result["wins"], result["break_even"], result["losses"]), (1, 1, 1))
        self.assertAlmostEqual(result["win_rate"], 1 / 3)
        self.assertEqual(result["cash"], 0)

    def test_lookback_applies_before_grouping_and_next_read_reflects_writes(self):
        self.config.TRADING_METRICS_LOOKBACK_DAYS = 2
        db.session.add(Trade(id=1, symbol="ETH/USDT", initial_size=3, entry_price=10))
        db.session.flush()
        db.session.add_all(
            [
                TradeUpdate(trade_id=1, timestamp=self.now - timedelta(days=3), pnl=9),
                TradeUpdate(trade_id=1, timestamp=self.now, pnl=-2),
            ]
        )
        db.session.commit()
        before = self.manager.get_trading_metrics()
        self.assertEqual(before["losses"], 1)
        self.assertEqual(before["open_positions"], 1)
        db.session.add(TradeUpdate(trade_id=1, timestamp=self.now, pnl=3))
        db.session.commit()
        after = self.manager.get_trading_metrics()
        self.assertEqual(after["wins"], 1)
        self.assertEqual(after["total_net_pnl"], Decimal(1))

    def test_history_is_bounded_with_deterministic_ties_in_two_queries(self):
        db.session.add_all(EquityLog(timestamp=self.now, equity=i, cash=i - 1) for i in range(1, 101))
        db.session.commit()
        statements = []

        def capture(conn, cursor, statement, params, context, executemany):
            statements.append(statement.lower())

        event.listen(db.engine, "before_cursor_execute", capture)
        try:
            result = self.manager.get_trading_metrics()
        finally:
            event.remove(db.engine, "before_cursor_execute", capture)
        self.assertEqual(len(statements), 2)
        self.assertIn("limit", statements[-1])
        self.assertEqual([r["equity"] for r in result["equity_history"]], [98, 99, 100])
        self.assertEqual(result["pnl_history"], [0, 1, 2])
        self.assertEqual(result["cash"], 99)
        self.assertTrue(result["cash_available"])
        self.assertTrue(result["equity_available"])

    def test_disabled_history_preserves_latest_snapshot_and_marks_legacy_cash_unknown(self):
        self.config.TRADING_METRICS_EQUITY_HISTORY_LIMIT = 0
        db.session.add(EquityLog(equity=Decimal("12.3456789001")))
        db.session.commit()
        result = self.manager.get_trading_metrics()
        self.assertTrue(result["equity_available"])
        self.assertEqual(result["equity"], Decimal("12.3456789001"))
        self.assertFalse(result["cash_available"])
        self.assertEqual(result["cash"], Decimal(0))
        self.assertEqual(result["equity_history"], [])
        self.assertEqual(result["pnl_history"], [])
