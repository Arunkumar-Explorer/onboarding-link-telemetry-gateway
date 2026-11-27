import threading
import time
from collections import defaultdict, deque

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy import select

from app.config import settings
from app.database import Database, hash_api_key
from app.models import Tenant


class SlidingWindowLimiter:
    def __init__(self, limit: int, window_seconds: int) -> None:
        self.limit = limit
        self.window_seconds = window_seconds
        self._requests: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, identity: str, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        cutoff = current - self.window_seconds
        with self._lock:
            bucket = self._requests[identity]
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.limit:
                return False
            bucket.append(current)
            return True

    def reset(self) -> None:
        with self._lock:
            self._requests.clear()


limiter = SlidingWindowLimiter(settings.rate_limit_requests, settings.rate_limit_window_seconds)


def require_api_key(
    request: Request,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> str:
    if not x_api_key:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="X-API-Key header is required")
    valid_default = x_api_key == settings.api_key
    valid_tenant = False
    database: Database = request.app.state.database
    if not valid_default:
        valid_tenant = database.has_api_key_hash(hash_api_key(x_api_key, settings.api_key_hash_secret))
    if not valid_default and not valid_tenant:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid API key")
    if not limiter.allow(x_api_key):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Rate limit exceeded")
    return x_api_key


def get_tenant_id_for_key(request: Request, key: str = Depends(require_api_key)) -> str | None:
    if key == settings.api_key:
        return None
    database: Database = request.app.state.database
    hashed = hash_api_key(key, settings.api_key_hash_secret)

    with database.session_factory() as session:
        tenant = session.scalar(select(Tenant).where(Tenant.api_key_hash == hashed))
        return tenant.id if tenant else None
