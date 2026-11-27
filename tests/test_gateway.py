import string
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from app.auth import limiter
from app.cache import cache
from app.database import Database
from app.main import create_app
from app.models import Link
from app.shortener import BASE62_ALPHABET, encode_base62, generate_short_code, validate_target_url
from app.telemetry import parse_user_agent, reset_telemetry

API_KEY = "dtp_link_live_key_99"
HEADERS = {"X-API-Key": API_KEY}


@pytest.fixture
def client(tmp_path):
    database = Database("sqlite:///" + str(tmp_path / "test.db").replace("\\", "/"))
    application = create_app(database)
    cache.reset()
    limiter.reset()
    reset_telemetry()
    with TestClient(application) as test_client:
        yield test_client
    database.reset()
    cache.reset()
    limiter.reset()
    reset_telemetry()


@pytest.mark.parametrize(
    ("number", "expected"),
    [(0, "0"), (1, "1"), (9, "9"), (10, "a"), (35, "z"), (36, "A"), (61, "Z"), (62, "10"), (3843, "ZZ")],
)
def test_base62_encoding(number, expected):
    assert encode_base62(number) == expected


def test_base62_large_number_round_trip():
    value = 62**10 + 987654321
    encoded = encode_base62(value)
    decoded = sum(BASE62_ALPHABET.index(character) * 62**power for power, character in enumerate(reversed(encoded)))
    assert decoded == value


def test_base62_rejects_negative_values():
    with pytest.raises(ValueError):
        encode_base62(-1)


def test_short_code_has_requested_length_and_alphabet():
    code = generate_short_code(18)
    assert len(code) == 18
    assert set(code) <= set(string.digits + string.ascii_letters)


def test_generated_short_codes_do_not_collide_in_sample():
    codes = {generate_short_code() for _ in range(500)}
    assert len(codes) == 500


@pytest.mark.parametrize("url", ["https://example.com", "http://localhost:8080/a?b=c"])
def test_http_target_urls_are_valid(url):
    validate_target_url(url)


@pytest.mark.parametrize("url", ["", "ftp://example.com/file", "example.com", "javascript:alert(1)"])
def test_non_http_target_urls_are_rejected(url):
    with pytest.raises(ValueError):
        validate_target_url(url)


def test_cache_miss_then_hit_and_exact_counters():
    cache.reset()
    assert cache.get("cache-case") == (None, "MISS")
    cache.set("cache-case", "https://example.com", None)
    assert cache.get("cache-case") == (cache.get("cache-case")[0], "HIT")
    assert (cache.hits, cache.misses) == (2, 1)


def test_cache_expired_value_is_a_miss():
    cache.reset()
    cache.set("expired-cache", "https://example.com", time.time() - 1)
    assert cache.get("expired-cache") == (None, "MISS")
    assert cache.misses == 1


def test_root_serves_dashboard_without_cache(client):
    response = client.get("/")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert "Simulate Bot Burst Attack" in response.text


def test_api_rejects_missing_api_key(client):
    response = client.get("/api/v1/links")
    assert response.status_code == 401


def test_api_rejects_invalid_api_key(client):
    response = client.get("/api/v1/links", headers={"X-API-Key": "invalid"})
    assert response.status_code == 401


def test_create_standard_link(client):
    response = client.post(
        "/api/v1/links",
        headers=HEADERS,
        json={"target_url": "https://example.com/borrower"},
    )
    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "active"
    assert body["target_url"] == "https://example.com/borrower"
    assert body["short_url"].endswith("/r/" + body["short_code"])


def test_create_link_rejects_non_http_url(client):
    response = client.post("/api/v1/links", headers=HEADERS, json={"target_url": "file:///etc/passwd"})
    assert response.status_code == 422


def test_custom_alias_is_supported(client):
    response = client.post(
        "/api/v1/links",
        headers=HEADERS,
        json={"target_url": "https://example.com", "custom_alias": "borrower_42"},
    )
    assert response.status_code == 201
    assert response.json()["short_code"] == "borrower_42"


def test_custom_alias_collision_returns_conflict(client):
    payload = {"target_url": "https://example.com", "custom_alias": "same-alias"}
    assert client.post("/api/v1/links", headers=HEADERS, json=payload).status_code == 201
    assert client.post("/api/v1/links", headers=HEADERS, json=payload).status_code == 409


def test_custom_alias_rejects_invalid_characters(client):
    response = client.post(
        "/api/v1/links",
        headers=HEADERS,
        json={"target_url": "https://example.com", "custom_alias": "not/valid"},
    )
    assert response.status_code == 422


def test_redirect_is_307_and_reports_cache_miss_then_hit(client):
    created = client.post("/api/v1/links", headers=HEADERS, json={"target_url": "https://example.com"}).json()
    first = client.get(f"/r/{created['short_code']}", follow_redirects=False)
    second = client.get(f"/r/{created['short_code']}", follow_redirects=False)
    assert first.status_code == second.status_code == 307
    assert first.headers["location"] == "https://example.com"
    assert first.headers["x-cache"] == "MISS"
    assert second.headers["x-cache"] == "HIT"
    assert float(second.headers["x-latency-ms"]) >= 0


def test_unknown_short_code_returns_404(client):
    assert client.get("/r/no-such-code").status_code == 404


def test_expired_link_returns_410(client):
    created = client.post(
        "/api/v1/links", headers=HEADERS, json={"target_url": "https://example.com", "expires_in_seconds": 10}
    ).json()
    database = client.app.state.database
    with database.session_factory() as session:
        session.execute(
            update(Link).where(Link.short_code == created["short_code"]).values(
                expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)
            )
        )
        session.commit()
    response = client.get(f"/r/{created['short_code']}", follow_redirects=False)
    assert response.status_code == 410
    assert "expired" in response.json()["detail"]


def test_one_time_link_burns_after_one_redirect(client):
    created = client.post(
        "/api/v1/links",
        headers=HEADERS,
        json={"target_url": "https://example.com/verify", "max_clicks": 1},
    ).json()
    assert client.get(f"/r/{created['short_code']}", follow_redirects=False).status_code == 307
    response = client.get(f"/r/{created['short_code']}", follow_redirects=False)
    assert response.status_code == 410
    assert "burned" in response.json()["detail"]


def test_burned_link_is_reported_in_inventory(client):
    created = client.post(
        "/api/v1/links", headers=HEADERS, json={"target_url": "https://example.com", "max_clicks": 1}
    ).json()
    client.get(f"/r/{created['short_code']}", follow_redirects=False)
    listed = client.get("/api/v1/links", headers=HEADERS).json()
    assert next(item for item in listed if item["short_code"] == created["short_code"])["status"] == "burned"


def test_revoke_link_invalidates_cache_and_blocks_redirect(client):
    created = client.post("/api/v1/links", headers=HEADERS, json={"target_url": "https://example.com"}).json()
    client.get(f"/r/{created['short_code']}", follow_redirects=False)
    assert client.delete(f"/api/v1/links/{created['short_code']}", headers=HEADERS).status_code == 204
    assert client.get(f"/r/{created['short_code']}", follow_redirects=False).status_code == 410
    assert cache.get(created["short_code"]) == (None, "MISS")


def test_delete_unknown_link_returns_404(client):
    assert client.delete("/api/v1/links/missing", headers=HEADERS).status_code == 404


def test_link_listing_includes_status_and_flags(client):
    created = client.post("/api/v1/links", headers=HEADERS, json={"target_url": "https://example.com"}).json()
    response = client.get("/api/v1/links", headers=HEADERS)
    assert response.status_code == 200
    assert response.json()[0]["short_code"] == created["short_code"]
    assert response.json()[0]["status"] == "active"
    assert response.json()[0]["flagged"] is False


def test_analytics_aggregates_cache_visitors_latency_and_devices(client):
    created = client.post("/api/v1/links", headers=HEADERS, json={"target_url": "https://example.com"}).json()
    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36"
    for _ in range(3):
        client.get(f"/r/{created['short_code']}", headers={"User-Agent": ua}, follow_redirects=False)
    analytics = client.get(f"/api/v1/analytics/{created['short_code']}", headers=HEADERS).json()
    assert analytics["total_clicks"] == 3
    assert analytics["unique_visitors"] == 1
    assert analytics["cache_hits"] == 2
    assert analytics["cache_misses"] == 1
    assert analytics["cache_hit_ratio"] == pytest.approx(2 / 3)
    assert analytics["p50_redirect_latency_ms"] >= 0
    assert analytics["p95_redirect_latency_ms"] >= 0
    assert analytics["device_breakdown"]["operating_system"] == {"Windows": 3}
    assert analytics["device_breakdown"]["browser"] == {"Chrome": 3}


def test_analytics_unknown_link_returns_404(client):
    assert client.get("/api/v1/analytics/missing", headers=HEADERS).status_code == 404


def test_ninth_click_in_five_seconds_flags_burst(client):
    created = client.post("/api/v1/links", headers=HEADERS, json={"target_url": "https://example.com"}).json()
    for _ in range(9):
        assert client.get(f"/r/{created['short_code']}", follow_redirects=False).status_code == 307
    analytics = client.get(f"/api/v1/analytics/{created['short_code']}", headers=HEADERS).json()
    assert analytics["total_clicks"] == 9
    assert analytics["fraud_alerts"]
    assert analytics["fraud_alerts"][0]["type"] == "BOT_BURST_DETECTED"


@pytest.mark.parametrize(
    ("user_agent", "expected"),
    [
        ("Mozilla/5.0 (Windows NT 10.0) Chrome/120.0", ("Windows", "Chrome")),
        ("Mozilla/5.0 (Macintosh; Intel Mac OS X) Safari/605.1", ("macOS", "Safari")),
        ("Mozilla/5.0 (Linux; Android 13) Chrome/120.0", ("Android", "Chrome")),
        ("Mozilla/5.0 (iPhone; CPU iPhone OS 17) Version/17 Safari/604.1", ("iOS", "Safari")),
        ("", ("Other", "Unknown")),
    ],
)
def test_user_agent_os_and_browser_detection(user_agent, expected):
    assert parse_user_agent(user_agent) == expected


def test_tenant_registration_returns_usable_scoped_key(client):
    registered = client.post("/api/v1/tenants", headers=HEADERS, json={"name": "Partner One"})
    assert registered.status_code == 201
    tenant_key = registered.json()["api_key"]
    created = client.post(
        "/api/v1/links",
        headers={"X-API-Key": tenant_key},
        json={"target_url": "https://example.com/tenant"},
    )
    assert created.status_code == 201
    assert created.json()["short_code"]


def test_tenant_cannot_list_or_read_another_tenants_links(client):
    master_link = client.post(
        "/api/v1/links", headers=HEADERS, json={"target_url": "https://example.com/master"}
    ).json()
    registered = client.post("/api/v1/tenants", headers=HEADERS, json={"name": "Partner Isolated"})
    tenant_headers = {"X-API-Key": registered.json()["api_key"]}
    tenant_link = client.post(
        "/api/v1/links", headers=tenant_headers, json={"target_url": "https://example.com/tenant"}
    ).json()

    listed = client.get("/api/v1/links", headers=tenant_headers).json()
    assert [link["short_code"] for link in listed] == [tenant_link["short_code"]]
    assert client.get(f"/api/v1/analytics/{master_link['short_code']}", headers=tenant_headers).status_code == 404
    assert client.delete(f"/api/v1/links/{master_link['short_code']}", headers=tenant_headers).status_code == 404


def test_default_key_can_list_links_across_tenants(client):
    registered = client.post("/api/v1/tenants", headers=HEADERS, json={"name": "Partner Visible"})
    client.post(
        "/api/v1/links",
        headers={"X-API-Key": registered.json()["api_key"]},
        json={"target_url": "https://example.com/tenant"},
    )
    assert len(client.get("/api/v1/links", headers=HEADERS).json()) == 1


def test_sliding_window_limiter_expires_old_requests():
    from app.auth import SlidingWindowLimiter

    rate_limiter = SlidingWindowLimiter(limit=2, window_seconds=10)
    assert rate_limiter.allow("partner", now=1)
    assert rate_limiter.allow("partner", now=2)
    assert not rate_limiter.allow("partner", now=3)
    assert rate_limiter.allow("partner", now=12)


def test_link_with_invalid_ttl_is_rejected(client):
    response = client.post(
        "/api/v1/links", headers=HEADERS, json={"target_url": "https://example.com", "expires_in_seconds": 0}
    )
    assert response.status_code == 422


def test_max_clicks_must_be_positive(client):
    response = client.post(
        "/api/v1/links", headers=HEADERS, json={"target_url": "https://example.com", "max_clicks": 0}
    )
    assert response.status_code == 422


def test_active_link_ttl_is_returned_as_utc(client):
    created = client.post(
        "/api/v1/links", headers=HEADERS, json={"target_url": "https://example.com", "expires_in_seconds": 30}
    ).json()
    assert created["expires_at"].endswith(("Z", "+00:00"))
    assert created["status"] == "active"


def test_analytics_counts_unique_visitors_from_anonymized_ip(client):
    created = client.post("/api/v1/links", headers=HEADERS, json={"target_url": "https://example.com"}).json()
    client.get(f"/r/{created['short_code']}", headers={"X-Forwarded-For": "192.0.2.10"}, follow_redirects=False)
    client.get(f"/r/{created['short_code']}", headers={"X-Forwarded-For": "192.0.2.11"}, follow_redirects=False)
    analytics = client.get(f"/api/v1/analytics/{created['short_code']}", headers=HEADERS).json()
    assert analytics["unique_visitors"] == 1


def test_burned_redirect_attempt_does_not_count_an_extra_click(client):
    created = client.post(
        "/api/v1/links", headers=HEADERS, json={"target_url": "https://example.com", "max_clicks": 1}
    ).json()
    client.get(f"/r/{created['short_code']}", follow_redirects=False)
    client.get(f"/r/{created['short_code']}", follow_redirects=False)
    link = client.app.state.database.get_link(created["short_code"])
    assert link.click_count == 1


def test_cache_invalidation_on_burn(client):
    created = client.post(
        "/api/v1/links", headers=HEADERS, json={"target_url": "https://example.com", "max_clicks": 1}
    ).json()
    client.get(f"/r/{created['short_code']}", follow_redirects=False)
    value, status = cache.get(created["short_code"])
    assert value is None
    assert status == "MISS"


def test_redirect_event_records_referer(client):
    created = client.post("/api/v1/links", headers=HEADERS, json={"target_url": "https://example.com"}).json()
    client.get(
        f"/r/{created['short_code']}",
        headers={"Referer": "https://partner.example/"},
        follow_redirects=False,
    )
    events = client.app.state.database.analytics_events(created["short_code"])
    assert events[0].referer == "https://partner.example/"
    assert len(events[0].visitor_hash) == 64


def test_link_lists_all_link_lifecycle_states(client):
    active = client.post("/api/v1/links", headers=HEADERS, json={"target_url": "https://active.example"}).json()
    expired = client.post(
        "/api/v1/links", headers=HEADERS, json={"target_url": "https://expired.example", "expires_in_seconds": 10}
    ).json()
    burned = client.post(
        "/api/v1/links", headers=HEADERS, json={"target_url": "https://burned.example", "max_clicks": 1}
    ).json()
    revoked = client.post("/api/v1/links", headers=HEADERS, json={"target_url": "https://revoked.example"}).json()
    database = client.app.state.database
    with database.session_factory() as session:
        session.execute(
            update(Link).where(Link.short_code == expired["short_code"]).values(
                expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)
            )
        )
        session.commit()
    client.get(f"/r/{burned['short_code']}", follow_redirects=False)
    client.delete(f"/api/v1/links/{revoked['short_code']}", headers=HEADERS)
    states = {link["short_code"]: link["status"] for link in client.get("/api/v1/links", headers=HEADERS).json()}
    assert states[active["short_code"]] == "active"
    assert states[expired["short_code"]] == "expired"
    assert states[burned["short_code"]] == "burned"
    assert states[revoked["short_code"]] == "revoked"
