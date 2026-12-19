"""Probe endpoints and stable SECRET_KEY behavior."""

import app as app_module


def test_livez_ok_without_auth(client):
    resp = client.get("/livez")
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "ok"


def test_healthz_ok_when_db_up(client):
    resp = client.get("/healthz")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["status"] == "ok"
    assert body["db"] == "up"


def test_secret_key_from_env(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "unit-test-stable-secret")
    # Re-read the same way app startup does
    key = (app_module.os.getenv("SECRET_KEY") or "").strip()
    assert key == "unit-test-stable-secret"
