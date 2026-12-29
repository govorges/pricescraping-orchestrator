from __future__ import annotations

import base64

import pytest

from orchestrator.settings import mask_url_password


def _basic(user: str, password: str) -> dict[str, str]:
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


@pytest.fixture
def locked(client, settings):
    settings.panel_password = "pässword"
    return client


def test_panel_is_open_without_a_password(client):
    assert client.get("/fleet/vendors").status_code == 200


@pytest.mark.parametrize("path", ["/", "/api/v1/vendors", "/metrics", "/fleet/storage", "/review", "/no-such-page"])
def test_everything_needs_the_password_once_set(locked, path):
    r = locked.get(path)
    assert r.status_code == 401 and "Basic" in r.headers["WWW-Authenticate"]
    assert locked.get(path, headers=_basic("admin", "wrong")).status_code == 401
    assert locked.get(path, headers=_basic("admin", "pässword")).status_code in (200, 404)


def test_health_and_ingest_keep_their_own_rules(locked):
    assert locked.get("/healthz").status_code == 200
    assert locked.post("/api/v1/ingest/scrape-results", json={}).status_code == 401
    r = locked.post("/api/v1/ingest/scrape-results", json={}, headers={"Authorization": "Bearer test-token"})
    assert r.status_code == 422


def test_cross_site_posts_are_refused(client):
    assert client.post("/fleet/storage/tidy", headers={"Origin": "https://evil.test"}).status_code == 403
    assert client.post("/fleet/storage/tidy", headers={"Origin": "null"}).status_code == 403
    assert client.post("/fleet/storage/tidy", headers={"Origin": "http://localhost"}).status_code == 303
    assert client.post("/fleet/storage/tidy").status_code == 303  # curl, scripts


def test_secrets_are_not_shown(client, settings):
    settings.ingest_token = "s3cret-token"
    settings.worker_env_redis_url = "redis://:hunter2@redis:6379/0"
    html = client.get("/fleet").get_data(as_text=True)
    assert "s3cret-token" not in html and "hunter2" not in html
    assert mask_url_password("postgresql+psycopg://u:p@h/db") == "postgresql+psycopg://u:***@h/db"
    assert mask_url_password("redis://redis:6379/0") == "redis://redis:6379/0"


def test_metrics(client, fake_redis):
    body = client.get("/metrics").get_data(as_text=True)
    assert "orchestrator_redis_up 1" in body
    assert 'orchestrator_runs{status="ok"} 0' in body


def test_metrics_report_redis_down(client, monkeypatch):
    def down(*_, **__):
        raise ConnectionError

    monkeypatch.setattr("orchestrator.api.metrics.stream_stats", down)
    r = client.get("/metrics")
    assert r.status_code == 200 and "orchestrator_redis_up 0" in r.get_data(as_text=True)
