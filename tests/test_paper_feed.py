import asyncio
import sys
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from skills.advanced.trading import paper_feed


START = 1_800_000_000


def bar(minute, close=100):
    return [(START + minute * 60) * 1000, 100, 101, 99, close, 10]


class PaperFeedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cfg = SimpleNamespace(
            MODE="paper",
            EXCHANGE_NAME="fake",
            PAPER_SYMBOL="BTC/USDT",
            PAPER_MAX_GAP_SEC=120,
            API_KEY="unused",
            API_SECRET="unused",
        )
        self.stop = asyncio.Event()
        self.bot = SimpleNamespace(process_market=AsyncMock())
        self.client = SimpleNamespace(fetch_ohlcv=AsyncMock(), close=AsyncMock())
        self.exchange = Mock(return_value=self.client)
        self.ccxt = SimpleNamespace(exchanges=["fake"], fake=self.exchange, NetworkError=ConnectionError)
        self.enterContext(
            patch.dict(
                sys.modules,
                {
                    "ccxt": SimpleNamespace(async_support=self.ccxt),
                    "ccxt.async_support": self.ccxt,
                },
            )
        )

    async def run_feed(self, responses, times):
        self.client.fetch_ohlcv.side_effect = responses
        clock = SimpleNamespace(time=Mock(side_effect=[START + t for t in times]), monotonic=Mock(return_value=0))
        waits = 0

        async def tick():
            nonlocal waits
            waits += 1
            if waits >= len(responses):
                self.stop.set()
            else:
                raise TimeoutError

        with patch.object(paper_feed, "time", clock), patch.object(self.stop, "wait", tick):
            await paper_feed.run_public_feed(self.stop, self.bot, self.cfg)

    async def test_public_only_no_prestart_bars_retries_and_emits_each_closed_bar_once(self):
        await self.run_feed(
            [
                [bar(-1), bar(0)],
                TimeoutError(),
                [bar(0), bar(1), bar(2)],
                [bar(0), bar(1), bar(2)],
                [bar(2), bar(3), bar(4)],
            ],
            [5, 5, 6, 15, 123, 124, 132, 133, 244, 245],
        )
        self.exchange.assert_called_once_with(
            {
                "enableRateLimit": True,
                "timeout": 3000,
                "options": {"defaultType": "spot"},
            }
        )
        self.client.fetch_ohlcv.assert_called_with("BTC/USDT", timeframe="1m", limit=3)
        states = [call.args[0] for call in self.bot.process_market.await_args_list]
        self.assertEqual(
            [datetime.fromtimestamp(START + m * 60, timezone.utc) for m in (1, 2, 3)], [s.ts for s in states]
        )
        self.assertEqual({"BTC/USDT"}, {s.symbol for s in states})
        self.client.close.assert_awaited_once()

    async def test_response_crossing_minute_boundary_ignores_unfinished_bar(self):
        await self.run_feed([[bar(0), bar(1)]], [5, 119, 121])
        self.bot.process_market.assert_not_awaited()

    async def test_mode_guard_before_client_creation_and_on_delivery(self):
        self.cfg.MODE = "live"
        with self.assertRaises(ValueError):
            await self.run_feed([], [])
        self.exchange.assert_not_called()
        self.cfg.MODE = "paper"

        async def switch(*args, **kwargs):
            self.cfg.MODE = "live"
            return [bar(1)]

        with self.assertRaises(ValueError):
            await self.run_feed(switch, [5, 124, 125])
        self.bot.process_market.assert_not_awaited()
        self.client.close.assert_awaited_once()

    async def test_invalid_response_rejects_whole_batch_and_closes_client(self):
        for rows in (
            [],
            [bar(-5)],
            [bar(1), bar(3)],
            [bar(1), bar(1)],
            [bar(1), bar(2, float("nan"))],
            [bar(1), bar(2, 200)],
            [bar(1)[:-1]],
            [bar(1), bar(0)],
        ):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                await self.run_feed([rows], [5, 123, 124])
            self.client.close.assert_awaited_once()
            self.client.close.reset_mock()
        self.bot.process_market.assert_not_awaited()

    async def test_excessive_gap_and_corrections_stop_delivery(self):
        for row, t in ((bar(4), 301), (bar(1, 99), 135), (bar(0), 135)):
            with self.subTest(row=row), self.assertRaises(ValueError):
                await self.run_feed([[bar(1)], [row]], [5, 123, 124, t, t + 1])
            self.bot.process_market.assert_awaited_once()
            self.bot.process_market.reset_mock()
            self.client.close.assert_awaited_once()
            self.client.close.reset_mock()

    async def test_outage_longer_than_max_gap_stops_feed(self):
        clock = SimpleNamespace(time=Mock(return_value=START), monotonic=Mock(side_effect=[0, 121]))
        self.client.fetch_ohlcv.side_effect = ConnectionError()
        with patch.object(paper_feed, "time", clock), self.assertRaisesRegex(RuntimeError, "timed out"):
            await paper_feed.run_public_feed(self.stop, self.bot, self.cfg)
        self.bot.process_market.assert_not_awaited()
        self.client.close.assert_awaited_once()

    async def test_broker_failures_are_not_retried_as_network_errors(self):
        self.bot.process_market.side_effect = OSError("account unavailable")
        with self.assertRaises(OSError):
            await self.run_feed([[bar(1)]], [5, 123, 124])
        self.bot.process_market.assert_awaited_once()
        self.client.close.assert_awaited_once()

    async def test_cancellation_always_closes_client(self):
        with self.assertRaises(asyncio.CancelledError):
            await self.run_feed([asyncio.CancelledError()], [5, 123])
        self.client.close.assert_awaited_once()
