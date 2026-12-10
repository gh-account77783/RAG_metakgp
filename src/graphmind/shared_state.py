"""What the server remembers in Redis: recent answers and each caller's request count.

Nothing depends on it. If Redis is missing or down, questions are answered again
and requests are counted in this process instead.
"""
from __future__ import annotations

from collections.abc import Callable
import hashlib
import json
import logging
import math
import threading
import time
from typing import Any

from .config import Settings

log = logging.getLogger(__name__)
ANSWERS, REQUESTS = "graphmind:answer:", "graphmind:rate:"


def connect(settings: Settings) -> Any | None:
    """A client that gives up quickly, or None when Redis is not configured."""
    if not settings.redis_url:
        return None
    import redis
    from redis.backoff import NoBackoff
    from redis.retry import Retry

    return redis.Redis.from_url(settings.redis_url, password=settings.redis_password or None,
                                socket_connect_timeout=0.5, socket_timeout=0.5, retry=Retry(NoBackoff(), 0))


class _Redis:
    """Runs one command, or returns None when Redis cannot."""

    def __init__(self, client: Any | None) -> None:
        self.client, self.failing = client, False

    def run(self, command: Callable[[Any], Any]) -> Any | None:
        if self.client is None:
            return None
        from redis import RedisError

        try:
            result = command(self.client)
        except RedisError as exc:
            if not self.failing:  # Once per outage, and without the address.
                log.warning("Redis is unavailable (%s); continuing without it", type(exc).__name__)
            self.failing = True
            return None
        self.failing = False
        return result


class AnswerCache:
    """Answers to exactly repeated questions. The caller makes names that cannot collide."""

    def __init__(self, client: Any, seconds: int) -> None:
        self.redis, self.seconds = _Redis(client), seconds

    def get(self, key: str) -> dict[str, Any] | None:
        stored = self.redis.run(lambda client: client.get(ANSWERS + key))
        try:
            value = json.loads(stored) if stored else None
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    def put(self, key: str, value: dict[str, Any]) -> None:
        self.redis.run(lambda client: client.set(ANSWERS + key, json.dumps(value).encode(), ex=self.seconds))

    def drop(self, key: str) -> None:
        self.redis.run(lambda client: client.delete(ANSWERS + key))

    def clear(self) -> None:
        def every_answer(client: Any) -> None:
            names = list(client.scan_iter(match=ANSWERS + "*", count=500))
            if names:
                client.delete(*names)
        self.redis.run(every_answer)


class RateLimit:
    """At most so many requests per caller in each clock minute. Zero means no limit."""

    def __init__(self, per_minute: int, client: Any | None = None, *,
                 clock: Callable[[], float] = time.time) -> None:
        self.per_minute, self.redis, self.clock = per_minute, _Redis(client), clock
        self._lock = threading.Lock()
        self._minute, self._counts = -1, {}

    def wait(self, caller: str) -> int:
        """Count one request. Returns the seconds to wait, or 0 to go ahead."""
        if not self.per_minute:
            return 0
        now = self.clock()
        minute = int(now // 60)
        name = f"{REQUESTS}{hashlib.sha256(caller.encode()).hexdigest()[:32]}:{minute}"

        def count(client: Any) -> int:
            total = client.incr(name)
            client.expire(name, 120)
            return int(total)
        here = self._count_here(minute, caller)  # Kept up to date so that an outage resets nothing.
        total = self.redis.run(count) or here
        return 0 if total <= self.per_minute else math.ceil((minute + 1) * 60 - now)

    def _count_here(self, minute: int, caller: str) -> int:
        with self._lock:
            if minute != self._minute:
                self._minute, self._counts = minute, {}
            self._counts[caller] = self._counts.get(caller, 0) + 1
            return self._counts[caller]
