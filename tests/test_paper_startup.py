import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from skills.advanced.trading import daemon_runner
from skills.advanced.trading.config import TradingConfig


class PaperStartupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.status = root / "status.json"
        self.config = SimpleNamespace(
            TRADING_STATUS_PATH=str(self.status), TRADING_STATUS_FILE_FALLBACK_ENABLED=True,
            REDIS_EVENT_BUS_REQUIRED=False, DB_USE_ALEMBIC=False,
        )
        self.cfg = TradingConfig()
        self.cfg.BASE_DIR = str(root)
        self.cfg.MODE = "paper"
        self.cfg.PAPER_FEED = "off"
        self.cfg.PAPER_STRATEGY_ENABLED = False
        self.enterContext(patch.object(daemon_runner, "Config", self.config))
        self.enterContext(patch.object(daemon_runner, "TradingConfig", return_value=self.cfg))
        self.redis = self.enterContext(patch.object(daemon_runner, "get_redis", return_value=None))
        self.enterContext(patch("core.life.LifeManager"))
        self.db = self.enterContext(patch("database.database_manager.DatabaseManager"))
        self.bot = self.enterContext(patch.object(daemon_runner, "TradingBot"))
        self.workers = self.enterContext(patch.object(daemon_runner, "_run_ready_trader"))

    async def assert_startup_failed(self, reason):
        with self.assertRaisesRegex(daemon_runner.TraderStartupError, reason):
            await daemon_runner.main()
        payload = json.loads(self.status.read_text())
        self.assertFalse(payload["is_running"])
        self.assertIn(reason, payload["setup_error"])
        self.workers.assert_not_awaited()

    async def test_missing_csv_fails_before_database_setup(self):
        self.cfg.PAPER_FEED = "csv"
        self.cfg.PAPER_CSV_PATH = "missing.csv"
        await self.assert_startup_failed("PAPER_CSV_PATH")
        self.db.assert_not_called()

    async def test_missing_required_redis_fails_startup(self):
        self.config.REDIS_EVENT_BUS_REQUIRED = True
        await self.assert_startup_failed("Required Redis event bus unavailable")
        self.db.assert_not_called()

    async def test_unhealthy_required_redis_fails_startup(self):
        self.config.REDIS_EVENT_BUS_REQUIRED = True
        self.redis.return_value = Mock()
        with (
            patch.object(daemon_runner, "redis_readiness_probe", return_value={"ok": False}),
            patch.object(daemon_runner, "redis_safe_call", return_value=True),
        ):
            await self.assert_startup_failed("Redis event bus readiness failed")
        self.db.assert_not_called()

    async def test_required_migration_failure_replaces_booting_status(self):
        self.config.DB_USE_ALEMBIC = self.config.DB_ALEMBIC_AUTO_UPGRADE = True
        self.config.DB_ALEMBIC_CONFIG = str(self.status.parent / "missing.ini")
        await self.assert_startup_failed("Alembic upgrade failed")
        self.db.assert_not_called()

    async def test_rejected_bot_setup_closes_database(self):
        self.bot.return_value.setup = AsyncMock(return_value=False)
        self.bot.return_value.last_setup_error = "invalid paper account"
        await self.assert_startup_failed("invalid paper account")
        self.db.return_value.shutdown.assert_called_once_with()
