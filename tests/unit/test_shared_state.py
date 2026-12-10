"""Redis is a convenience: without it, answers are only slower and limits still hold."""
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

import redis

from graphmind.config import Settings
from graphmind.errors import ConfigurationError
from graphmind.shared_state import AnswerCache, RateLimit, connect


class FakeRedis:
    """The few commands used, with an outage switch."""

    def __init__(self):
        self.values, self.expiry, self.down = {}, {}, False

    def _up(self):
        if self.down:
            raise redis.ConnectionError("secret-host refused")

    def get(self, key):
        self._up()
        return self.values.get(key)

    def set(self, key, value, ex):
        self._up()
        self.values[key], self.expiry[key] = value, ex

    def delete(self, *keys):
        self._up()
        for key in keys:
            self.values.pop(key, None)

    def scan_iter(self, match, count):
        self._up()
        return iter([key for key in self.values if key.startswith(match.rstrip("*"))])

    def incr(self, key):
        self._up()
        self.values[key] = int(self.values.get(key, 0)) + 1
        return self.values[key]

    def expire(self, key, seconds):
        self._up()
        self.expiry[key] = seconds


class AnswerCacheTests(unittest.TestCase):
    def setUp(self):
        self.redis = FakeRedis()
        self.cache = AnswerCache(self.redis, 60)

    def test_an_answer_is_remembered_for_the_set_time_under_an_unreadable_name(self):
        self.cache.put("key", {"answer": "Überraschung"})
        self.assertEqual(self.cache.get("key"), {"answer": "Überraschung"})
        self.assertEqual(list(self.redis.expiry.values()), [60])

    def test_clearing_forgets_answers_and_leaves_everything_else(self):
        for number in range(3):
            self.cache.put(str(number), {})
        self.redis.values["graphmind:rate:x"] = 5
        self.cache.clear()
        self.assertEqual(self.redis.values, {"graphmind:rate:x": 5})
        self.cache.clear()  # Nothing left to delete.

    def test_an_outage_or_damaged_entry_is_only_a_miss(self):
        self.redis.values["graphmind:answer:bad"] = b"\xff{"
        self.redis.values["graphmind:answer:list"] = b"[]"
        self.assertIsNone(self.cache.get("bad"))
        self.assertIsNone(self.cache.get("list"))
        self.redis.down = True
        with self.assertLogs("graphmind.shared_state", "WARNING") as logs:
            self.assertIsNone(self.cache.get("key"))
            self.cache.put("key", {})
            self.cache.drop("key")
            self.cache.clear()
        self.assertNotIn("secret-host", "".join(logs.output))
        self.assertEqual(len(logs.output), 1)  # Say so once, not on every request.


class RateLimitTests(unittest.TestCase):
    def setUp(self):
        self.now = 1200.0
        self.redis = FakeRedis()

    def limit(self, client, per_minute=3):
        return RateLimit(per_minute, client, clock=lambda: self.now)

    def test_each_caller_gets_its_own_allowance_each_minute(self):
        for client in (self.redis, None):
            with self.subTest(redis=client is not None):
                self.now = 1230.0
                limit = self.limit(client)
                self.assertEqual([limit.wait("red") for _ in range(5)], [0, 0, 0, 30, 30])
                self.assertEqual(limit.wait("blue"), 0)
                self.now = 1260.0
                self.assertEqual(limit.wait("red"), 0)

    def test_two_servers_share_one_allowance_through_redis(self):
        first, second = self.limit(self.redis), self.limit(self.redis)
        self.assertEqual([first.wait("red"), second.wait("red"), first.wait("red")], [0, 0, 0])
        self.assertGreater(second.wait("red"), 0)
        self.assertTrue(all(value == 120 for value in self.redis.expiry.values()))
        self.assertNotIn("red", "".join(self.redis.values))

    def test_the_limit_still_holds_when_redis_fails(self):
        self.redis.down = True
        limit = self.limit(self.redis)
        self.assertEqual([limit.wait("red") for _ in range(4)][:3], [0, 0, 0])
        self.assertGreater(limit.wait("red"), 0)

    def test_zero_means_no_limit(self):
        limit = self.limit(self.redis, 0)
        self.assertEqual({limit.wait("red") for _ in range(500)}, {0})
        self.assertEqual(self.redis.values, {})


class SettingsTests(unittest.TestCase):
    def settings(self, **values):
        with tempfile.TemporaryDirectory() as root:
            settings = replace(Settings(data_dir=Path(root), allowed_import_roots=(Path(root),)), **values)
            settings.validate()
            return settings

    def test_no_address_means_no_redis(self):
        self.assertIsNone(connect(self.settings()))

    def test_the_password_is_kept_out_of_the_address_and_diagnostics(self):
        with self.assertRaises(ConfigurationError):
            self.settings(redis_url="redis://:hunter2@127.0.0.1:6379/0")
        settings = self.settings(redis_url="redis://127.0.0.1:6379/0", redis_password="hunter2")
        self.assertNotIn("hunter2", repr(settings) + str(settings.diagnostics()))
        client = connect(settings)
        self.assertEqual(client.connection_pool.connection_kwargs["password"], "hunter2")
        self.assertLessEqual(client.connection_pool.connection_kwargs["socket_timeout"], 1)

    def test_unusable_values_are_refused(self):
        for values in ({"redis_url": "http://127.0.0.1"}, {"answer_cache_seconds": -1},
                       {"caller_requests_per_minute": -1}, {"metrics_port": -1}, {"metrics_port": 70000}):
            with self.subTest(values=values), self.assertRaises(ConfigurationError):
                self.settings(**values)
