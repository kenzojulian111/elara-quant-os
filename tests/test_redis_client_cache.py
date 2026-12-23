import unittest
from unittest.mock import Mock, patch

from utils import redis_helper as helper


class RedisClientCacheTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.multiple(
            helper, _REDIS_POOL=None, _REDIS_POOL_URL="", _REDIS_CLIENT=None,
            _REDIS_NEXT_RETRY_TS=0.0, _REDIS_LAST_PING_TS=0.0, _REDIS_LAST_PING_OK=False,
        ))
        self.url = self.enterContext(patch.object(helper, "_redis_url", return_value="redis://localhost/1"))
        self.pool = self.enterContext(patch.object(helper, "_build_pool"))
        self.client = self.enterContext(patch.object(helper.redis, "Redis"))

    def test_new_target_bypasses_ping_cache_and_reconnect_always_pings(self):
        one, two, three = Mock(), Mock(), Mock()
        self.client.side_effect = [one, two, three]
        self.assertIs(one, helper.get_redis())
        self.assertIs(one, helper.get_redis())
        one.ping.assert_called_once()
        self.url.return_value = "redis://localhost/2"
        self.assertIs(two, helper.get_redis())
        two.ping.assert_called_once()
        self.assertIs(three, helper.get_redis(force_reconnect=True))
        three.ping.assert_called_once()
        self.assertEqual(2, self.pool.call_count)

    def test_backoff_is_shared_only_by_callers_using_failed_target(self):
        self.pool.side_effect = [OSError("pool unavailable"), Mock()]
        with patch.object(helper.time, "time", return_value=1000):
            self.assertIsNone(helper.get_redis())
            self.assertIsNone(helper.get_redis())
            self.pool.assert_called_once()
            self.url.return_value = "redis://localhost/2"
            self.assertIsNotNone(helper.get_redis())
            self.assertEqual(2, self.pool.call_count)
