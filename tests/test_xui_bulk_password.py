"""Bulk XUI password reset (admin-only)."""

from unittest.mock import MagicMock, patch

import pytest

from xui_client import XUIClient, XUIClientError
import app as app_module


def test_set_line_password_posts_password_without_package():
    client = XUIClient("sess")
    client.verify_session = lambda: True
    client.find_line_id = lambda username: "42"
    client.get_line_form_defaults = lambda line_id: {
        "username": "user1",
        "member_id": "9",
        "orig_package": "1 Month",
        "max_connections": "1",
        "exp_date": "2027-01-01 12:00",
        "contact": "",
        "reseller_notes": "",
        "isp_clear": "",
        "bouquets": ["1", "2"],
    }
    session = MagicMock()
    client.session = session
    session.post.return_value = MagicMock(
        status_code=200,
        url="https://panel.example/post.php",
        text='{"result":true}',
        json=lambda: {"result": True},
    )
    session.post.return_value.raise_for_status = lambda: None

    result = client.set_line_password(password="NewPass1", username="user1")
    assert result["ok"] is True
    assert result["line_id"] == "42"
    files = session.post.call_args.kwargs["files"]
    names = [f[0] for f in files]
    assert "password" in names
    assert "package" not in names
    assert "package_cost" not in names
    pw = next(f for f in files if f[0] == "password")
    assert pw[1][1] == "NewPass1"


def test_set_line_password_requires_password():
    client = XUIClient("sess")
    with pytest.raises(XUIClientError, match="required"):
        client.set_line_password(password="", username="u")


def test_bulk_password_selected_success(admin_client, monkeypatch):
    class FakeXUI:
        def __init__(self):
            self.calls = []

        def set_line_password(self, password, username=None, line_id=None):
            self.calls.append((password, username, line_id))
            return {"ok": True, "username": username, "line_id": line_id or "1"}

    fake = FakeXUI()
    monkeypatch.setattr(app_module, "get_verified_xui_client", lambda conn: fake)

    resp = admin_client.post(
        "/xui/bulk-password",
        json={
            "password": "GlobalReset1",
            "confirm_password": "GlobalReset1",
            "confirm_text": "RESET",
            "scope": "selected",
            "usernames": ["alice01", "bob02"],
        },
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["success_count"] == 2
    assert data["fail_count"] == 0
    assert [c[1] for c in fake.calls] == ["alice01", "bob02"]


def test_bulk_password_all_skips_disabled(admin_client, monkeypatch):
    class FakeXUI:
        def get_all_lines(self, include_trials=False):
            return [
                {"line_id": "1", "username": "keep", "is_trial": False, "is_disabled": False},
                {"line_id": "2", "username": "off", "is_trial": False, "is_disabled": True},
            ]

        def set_line_password(self, password, username=None, line_id=None):
            return {"ok": True, "username": username, "line_id": line_id}

    monkeypatch.setattr(app_module, "get_verified_xui_client", lambda conn: FakeXUI())
    resp = admin_client.post(
        "/xui/bulk-password",
        json={
            "password": "GlobalReset1",
            "confirm_password": "GlobalReset1",
            "confirm_text": "RESET",
            "scope": "all",
        },
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["succeeded"] == ["keep"]
    assert data["success_count"] == 1


def test_bulk_password_requires_reset_confirm(admin_client, monkeypatch):
    monkeypatch.setattr(app_module, "get_verified_xui_client", lambda conn: object())
    resp = admin_client.post(
        "/xui/bulk-password",
        json={
            "password": "GlobalReset1",
            "confirm_password": "GlobalReset1",
            "confirm_text": "yes",
            "scope": "selected",
            "usernames": ["alice01"],
        },
    )
    assert resp.status_code == 400


def test_bulk_password_staff_forbidden(staff_client):
    resp = staff_client.post(
        "/xui/bulk-password",
        json={
            "password": "GlobalReset1",
            "confirm_password": "GlobalReset1",
            "confirm_text": "RESET",
            "scope": "selected",
            "usernames": ["alice01"],
        },
    )
    assert resp.status_code == 403


def test_admin_nav_has_bulk_password(admin_client):
    html = admin_client.get("/").get_data(as_text=True)
    assert "Bulk Password Reset" in html
    assert "openXuiBulkPasswordModal" in html


def test_staff_nav_hides_bulk_password(staff_client):
    html = staff_client.get("/").get_data(as_text=True)
    assert "openXuiBulkPasswordModal" not in html
