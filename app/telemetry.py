import asyncio
import hashlib
import logging
import threading
import time
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from typing import Any

from app.config import settings
from app.database import Database

logger = logging.getLogger(__name__)
_bursts: dict[str, deque[float]] = defaultdict(deque)
_burst_lock = threading.Lock()
_BURST_WINDOW_SECONDS = 5.0
_BURST_THRESHOLD = 8


def parse_user_agent(user_agent: str | None) -> tuple[str, str]:
    value = user_agent or ""
    lower = value.lower()
    if "windows" in lower:
        os_name = "Windows"
    elif "iphone" in lower or "ipad" in lower or "ios" in lower:
        os_name = "iOS"
    elif "android" in lower:
        os_name = "Android"
    elif "mac os" in lower or "macintosh" in lower:
        os_name = "macOS"
    elif "linux" in lower:
        os_name = "Linux"
    else:
        os_name = "Other"
    if "edg/" in lower:
        browser = "Edge"
    elif "opr/" in lower or "opera" in lower:
        browser = "Opera"
    elif "chrome/" in lower or "crios/" in lower:
        browser = "Chrome"
    elif "firefox/" in lower or "fxios/" in lower:
        browser = "Firefox"
    elif "safari/" in lower:
        browser = "Safari"
    elif not value:
        browser = "Unknown"
    else:
        browser = "Other"
    return os_name, browser


def _record_anomaly(short_code: str, now: float) -> str | None:
    with _burst_lock:
        bucket = _bursts[short_code]
        cutoff = now - _BURST_WINDOW_SECONDS
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        bucket.append(now)
        if len(bucket) > _BURST_THRESHOLD:
            return "BOT_BURST_DETECTED"
        return None


async def record_click(database: Database, event: dict[str, Any]) -> None:
    timestamp = event["timestamp"]
    event["anomaly"] = _record_anomaly(event["short_code"], time.monotonic())
    try:
        await asyncio.to_thread(database.add_click_event, event)
    except Exception:
        logger.exception("Failed to persist click telemetry for %s", event["short_code"])


def build_click_event(
    short_code: str,
    ip_address: str,
    referer: str | None,
    user_agent: str | None,
    latency_ms: float,
    cache_status: str,
) -> dict[str, Any]:
    visitor_hash = hashlib.sha256(
        (settings.api_key_hash_secret + ip_address).encode("utf-8")
    ).hexdigest()
    operating_system, browser = parse_user_agent(user_agent)
    return {
        "short_code": short_code,
        "timestamp": datetime.now(timezone.utc),
        "visitor_hash": visitor_hash,
        "referer": referer,
        "user_agent": user_agent,
        "operating_system": operating_system,
        "browser": browser,
        "redirect_latency_ms": round(latency_ms, 3),
        "cache_status": cache_status,
        "anomaly": None,
    }


def reset_telemetry() -> None:
    with _burst_lock:
        _bursts.clear()
