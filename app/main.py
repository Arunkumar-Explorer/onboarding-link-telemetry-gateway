import asyncio
import secrets
import statistics
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select

from app.auth import get_tenant_id_for_key, require_api_key
from app.cache import cache
from app.config import settings
from app.database import Database, hash_api_key, utc_now
from app.models import ClickEvent, Link
from app.shortener import create_link as create_short_link
from app.telemetry import build_click_event, record_click, reset_telemetry

_FRONTEND = Path(__file__).resolve().parent.parent / "frontend" / "index.html"


class LinkCreate(BaseModel):
    target_url: str = Field(min_length=8, max_length=2048)
    custom_alias: str | None = Field(default=None, min_length=3, max_length=32, pattern=r"^[A-Za-z0-9_-]+$")
    expires_in_seconds: int | None = Field(default=None, ge=1, le=31_536_000)
    max_clicks: int | None = Field(default=None, ge=1)

    @field_validator("target_url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        from app.shortener import validate_target_url

        validate_target_url(value)
        return value


class TenantCreate(BaseModel):
    name: str = Field(min_length=2, max_length=160)


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _link_status(link: Link, now: datetime | None = None) -> str:
    current = now or utc_now()
    expires_at = _aware(link.expires_at)
    if link.revoked:
        return "revoked"
    if expires_at is not None and expires_at <= current:
        return "expired"
    if link.max_clicks is not None and link.click_count >= link.max_clicks:
        return "burned"
    return "active"


def _is_flagged(database: Database, short_code: str) -> bool:
    with database.session_factory() as session:
        return session.scalar(
            select(ClickEvent.id).where(
                ClickEvent.short_code == short_code,
                ClickEvent.anomaly == "BOT_BURST_DETECTED",
            ).limit(1)
        ) is not None


def _link_payload(link: Link, database: Database) -> dict[str, Any]:
    expires_at = _aware(link.expires_at)
    return {
        "short_code": link.short_code,
        "target_url": link.target_url,
        "short_url": settings.public_base_url.rstrip("/") + "/r/" + link.short_code,
        "created_at": _aware(link.created_at),
        "expires_at": expires_at,
        "max_clicks": link.max_clicks,
        "click_count": link.click_count,
        "status": _link_status(link),
        "flagged": _is_flagged(database, link.short_code),
    }


def create_app(database: Database | None = None) -> FastAPI:
    application = FastAPI(
        title="High-Throughput KYC & Consent Link Telemetry Gateway",
        version="1.0.0",
        description="Tenant-aware onboarding links, low-latency redirects, and click analytics.",
    )
    application.state.database = database or Database(settings.effective_database_url)

    @application.get("/", include_in_schema=False)
    async def dashboard() -> FileResponse:
        return FileResponse(_FRONTEND, headers={"Cache-Control": "no-store"})

    @application.post("/api/v1/tenants", status_code=status.HTTP_201_CREATED)
    async def register_tenant(
        payload: TenantCreate,
        request: Request,
        _: str = Depends(require_api_key),
    ) -> dict[str, str]:
        api_key = "dtp_link_live_" + secrets.token_urlsafe(32)
        tenant = request.app.state.database.create_tenant(
            payload.name, hash_api_key(api_key, settings.api_key_hash_secret)
        )
        return {"tenant_id": tenant.id, "name": tenant.name, "api_key": api_key}

    @application.post("/api/v1/links", status_code=status.HTTP_201_CREATED)
    async def create_link(
        payload: LinkCreate,
        request: Request,
        tenant_id: str | None = Depends(get_tenant_id_for_key),
    ) -> dict[str, Any]:
        database: Database = request.app.state.database
        link, created = create_short_link(
            database,
            payload.target_url,
            payload.custom_alias,
            payload.expires_in_seconds,
            payload.max_clicks,
            tenant_id,
        )
        if not created or link is None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Custom alias is already in use")
        return _link_payload(link, database)

    @application.get("/api/v1/links")
    async def list_links(
        request: Request,
        tenant_id: str | None = Depends(get_tenant_id_for_key),
    ) -> list[dict[str, Any]]:
        database: Database = request.app.state.database
        links = database.list_links()
        if tenant_id is not None:
            links = [link for link in links if link.tenant_id == tenant_id]
        return [_link_payload(link, database) for link in links]

    @application.delete("/api/v1/links/{short_code}", status_code=status.HTTP_204_NO_CONTENT)
    async def revoke_link(
        short_code: str,
        request: Request,
        tenant_id: str | None = Depends(get_tenant_id_for_key),
    ) -> Response:
        database: Database = request.app.state.database
        link = database.get_link(short_code)
        if link is None or (tenant_id is not None and link.tenant_id != tenant_id):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Link not found")
        database.revoke(short_code)
        await asyncio.to_thread(cache.invalidate, short_code)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @application.get("/api/v1/analytics/{short_code}")
    async def analytics(
        short_code: str,
        request: Request,
        tenant_id: str | None = Depends(get_tenant_id_for_key),
    ) -> dict[str, Any]:
        database: Database = request.app.state.database
        link = database.get_link(short_code)
        if link is None or (tenant_id is not None and link.tenant_id != tenant_id):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Link not found")
        events = database.analytics_events(short_code)
        latencies = [event.redirect_latency_ms for event in events]
        cache_hits = sum(event.cache_status == "HIT" for event in events)
        device_breakdown: dict[str, dict[str, int]] = {"operating_system": {}, "browser": {}}
        for event in events:
            os_counts = device_breakdown["operating_system"]
            browser_counts = device_breakdown["browser"]
            os_counts[event.operating_system] = os_counts.get(event.operating_system, 0) + 1
            browser_counts[event.browser] = browser_counts.get(event.browser, 0) + 1
        latencies.sort()
        return {
            "short_code": short_code,
            "total_clicks": len(events),
            "unique_visitors": len({event.visitor_hash for event in events}),
            "cache_hits": cache_hits,
            "cache_misses": len(events) - cache_hits,
            "cache_hit_ratio": cache_hits / len(events) if events else 0.0,
            "p50_redirect_latency_ms": round(statistics.median(latencies), 3) if latencies else 0.0,
            "p95_redirect_latency_ms": round(latencies[max(0, int(len(latencies) * 0.95) - 1)], 3)
            if latencies
            else 0.0,
            "device_breakdown": device_breakdown,
            "fraud_alerts": [
                {
                    "type": event.anomaly,
                    "timestamp": _aware(event.timestamp).isoformat(),
                }
                for event in events
                if event.anomaly
            ],
        }

    @application.get("/r/{short_code}", name="redirect")
    async def redirect(
        short_code: str,
        request: Request,
        background_tasks: BackgroundTasks,
    ) -> RedirectResponse:
        started = time.perf_counter()
        database: Database = request.app.state.database
        cached_value, cache_status = await asyncio.to_thread(cache.get, short_code)
        link = await asyncio.to_thread(database.consume_click, short_code, utc_now())
        if link is None:
            existing = await asyncio.to_thread(database.get_link, short_code)
            if existing is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Link not found")
            await asyncio.to_thread(cache.invalidate, short_code)
            reason = _link_status(existing)
            if reason == "active":
                reason = "unavailable"
            raise HTTPException(
                status_code=status.HTTP_410_GONE,
                detail=f"Link is {reason}",
            )

        cache_is_current = cached_value is not None and cached_value.target_url == link.target_url
        if not cache_is_current:
            expiry = _aware(link.expires_at)
            await asyncio.to_thread(
                cache.set,
                short_code,
                link.target_url,
                expiry.timestamp() if expiry is not None else None,
            )
        if link.max_clicks is not None and link.click_count >= link.max_clicks:
            await asyncio.to_thread(cache.invalidate, short_code)

        latency_ms = (time.perf_counter() - started) * 1000
        visitor_ip = request.client.host if request.client else "unknown"
        background_tasks.add_task(
            record_click,
            database,
            build_click_event(
                short_code,
                visitor_ip,
                request.headers.get("referer"),
                request.headers.get("user-agent"),
                latency_ms,
                cache_status,
            ),
        )
        return RedirectResponse(
            url=cached_value.target_url if cache_is_current else link.target_url,
            status_code=status.HTTP_307_TEMPORARY_REDIRECT,
            headers={
                "X-Cache": cache_status,
                "X-Latency-Ms": f"{latency_ms:.3f}",
            },
        )

    return application


app = create_app()
