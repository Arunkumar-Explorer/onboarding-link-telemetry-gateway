# KYC & Consent Link Telemetry Gateway

A Python 3.11+ FastAPI service for creating borrower onboarding links, enforcing expiry and one-time use, recording redirect telemetry, and inspecting traffic from a small operator dashboard.

## Architecture

- **FastAPI API** (`app/main.py`) handles tenant registration, link creation and revocation, redirects, and per-link analytics.
- **SQLAlchemy persistence** (`app/database.py`, `app/models.py`) stores partners, links, click events, expiry, revocation, and click limits. SQLite is the local default; MySQL is supported through the configured SQLAlchemy URL and PyMySQL driver.
- **Redirect cache** (`app/cache.py`) uses Redis when configured, with a process-memory fallback for local development. Link metadata is cached by short code.
- **Telemetry and anomaly detection** (`app/telemetry.py`) records click events in FastAPI background tasks and derives anonymized visitor, device, and latency analytics.
- **Operator dashboard** (`frontend/index.html`) provides link management, test actions, KPI cards, and latency/device charts.

### Redis Cache-Aside redirect flow

For each `GET /r/{short_code}`, the gateway checks the redirect cache and reports `X-Cache: HIT` or `MISS`. It validates and consumes the link against persistent state before returning a `307`, so cached metadata cannot bypass expiry, revocation, or click limits. On a miss, the target URL is loaded from the database and cached; cache hits serve the cached target. Revocation and one-time-link burn immediately invalidate the short-code entry. Cache and redirect latency are exposed for analytics.

### One-time KYC links and `410 Gone`

Create a one-use verification link with `max_clicks: 1`. The gateway atomically increments the stored click count only while the link remains eligible. The first successful redirect is returned normally and burns the link; subsequent attempts receive `410 Gone`. Expired and revoked links also return `410 Gone`. Burn and revocation both purge redirect-cache metadata.

### Burst-click bot anomaly detection

Telemetry tracks clicks per short code in a rolling five-second window. Once a link receives more than eight clicks in that window, its click events are marked `BOT_BURST_DETECTED`. Analytics returns these fraud alerts, and the dashboard reflects flagged links.

## Quickstart

The default configuration needs no external services: SQLAlchemy stores data in `gateway.db` and redirect metadata uses an in-memory cache. From the project root:

```text
python -m pip install -r requirements.txt
python -m pytest -v
uvicorn app.main:app --port 8002
```

Open [http://localhost:8002](http://localhost:8002). The interactive API reference is at `/docs`.

The default development API key is `dtp_link_live_key_99`. Send it as `X-API-Key` for API operations. Set `API_KEY` and `API_KEY_HASH_SECRET` before deploying. Configuration is read from environment variables or `.env`; `USE_IN_MEMORY_FALLBACK` defaults to `true`. To use the wired MySQL and Redis drivers, set it to `false` and configure `DATABASE_URL` (or `MYSQL_URL`) and `REDIS_URL`.

## API

- `POST /api/v1/tenants` registers a partner and returns a one-time API key.
- `POST /api/v1/links` creates a standard, expiring, one-time, or custom-alias link.
- `GET /r/{short_code}` returns a `307` redirect, or `410 Gone` if expired, revoked, or burned.
- `GET /api/v1/links` lists links with active/expired/burned/revoked and anomaly state.
- `GET /api/v1/analytics/{short_code}` aggregates visitors, cache behavior, latency, devices, and alerts.
- `DELETE /api/v1/links/{short_code}` revokes the link and invalidates redirect cache data.

Example:

```powershell
curl.exe -X POST http://localhost:8002/api/v1/links `
  -H "X-API-Key: dtp_link_live_key_99" `
  -H "Content-Type: application/json" `
  -d '{\"target_url\":\"https://example.com/kyc\",\"max_clicks\":1}'
```

The rate limiter uses a per-key sliding window. Click events are recorded in FastAPI background tasks; IP addresses are stored only as keyed hashes. A burst is flagged after more than eight clicks for one link in five seconds.

## Docker services

`docker compose up --build` starts the API with MySQL and Redis. This deployment mode disables local fallback; provide a production-safe `API_KEY_HASH_SECRET` and override the example API key before exposing it to users.
