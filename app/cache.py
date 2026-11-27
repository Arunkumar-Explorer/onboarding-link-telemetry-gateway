import logging
import threading
import time
from dataclasses import dataclass
from typing import Any

from app.config import settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CacheValue:
    target_url: str
    expires_at: float | None


class RedirectCache:
    def __init__(self) -> None:
        self._memory: dict[str, CacheValue] = {}
        self._lock = threading.RLock()
        self.hits = 0
        self.misses = 0
        self._redis: Any = None
        if not settings.use_in_memory_fallback:
            try:
                from redis import Redis

                self._redis = Redis.from_url(settings.redis_url, decode_responses=True)
                self._redis.ping()
            except Exception:
                logger.exception("Redis unavailable; redirect cache is using process memory")
                self._redis = None

    def get(self, short_code: str) -> tuple[CacheValue | None, str]:
        try:
            if self._redis is not None:
                raw = self._redis.get("gateway:redirect:" + short_code)
                if raw:
                    target_url, expiry = raw.split("\n", 1)
                    value = CacheValue(target_url, float(expiry) if expiry else None)
                    with self._lock:
                        self.hits += 1
                    return value, "HIT"
        except Exception:
            logger.exception("Redis cache read failed; falling back to process memory")
        with self._lock:
            value = self._memory.get(short_code)
            if value and value.expires_at is not None and value.expires_at <= time.time():
                self._memory.pop(short_code, None)
                value = None
            if value is not None:
                self.hits += 1
                return value, "HIT"
            self.misses += 1
            return None, "MISS"

    def set(self, short_code: str, target_url: str, expires_at: float | None) -> None:
        value = CacheValue(target_url, expires_at)
        with self._lock:
            self._memory[short_code] = value
        if self._redis is not None:
            try:
                ttl = max(1, int(expires_at - time.time())) if expires_at is not None else None
                self._redis.set(
                    "gateway:redirect:" + short_code,
                    target_url + "\n" + (str(expires_at) if expires_at is not None else ""),
                    ex=ttl,
                )
            except Exception:
                logger.exception("Redis cache write failed; retained value in process memory")

    def invalidate(self, short_code: str) -> None:
        with self._lock:
            self._memory.pop(short_code, None)
        if self._redis is not None:
            try:
                self._redis.delete("gateway:redirect:" + short_code)
            except Exception:
                logger.exception("Redis cache invalidation failed")

    def reset(self) -> None:
        with self._lock:
            self._memory.clear()
            self.hits = 0
            self.misses = 0
        if self._redis is not None:
            try:
                self._redis.delete(*self._redis.keys("gateway:redirect:*"))
            except Exception:
                logger.exception("Redis cache reset failed")


cache = RedirectCache()
