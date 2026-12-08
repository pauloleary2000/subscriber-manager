"""XUI expiring 3d/7d banner counts and admin-only UI hook."""

import app as app_module


def test_count_xui_expiring_buckets():
    lines = [
        {"username": "a", "days_left": 2.0},
        {"username": "b", "days_left": 6.0},
        {"username": "c", "days_left": -1.0},
        {"username": "d", "days_left": 7.0},
        {"username": "e", "days_left": 8.0},  # outside 7d window if present
    ]
    count_3d, count_7d = app_module._count_xui_expiring_buckets(lines)
    assert count_3d == 2  # 2.0 and -1.0
    assert count_7d == 4  # all except 8.0


def test_expiring_week_includes_counts(admin_client, monkeypatch):
    class FakeXUI:
        def verify_session(self):
            return True

        def get_credits(self):
            return 9

        def get_lines_expiring_within(self, days=7, include_recently_expired_days=3):
            return [
                {
                    "line_id": "1",
                    "username": "soon",
                    "owner": "r",
                    "status": "Active",
                    "max_connections": "1",
                    "exp_date": "2026-12-10 12:00",
                    "days_left": 2.0,
                    "is_expired": False,
                },
                {
                    "line_id": "2",
                    "username": "later",
                    "owner": "r",
                    "status": "Active",
                    "max_connections": "1",
                    "exp_date": "2026-12-14 12:00",
                    "days_left": 6.0,
                    "is_expired": False,
                },
            ]

    monkeypatch.setattr(app_module, "get_verified_xui_client", lambda conn: FakeXUI())
    resp = admin_client.get("/xui/expiring-week")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["count_3d"] == 1
    assert data["count_7d"] == 2
    assert len(data["lines"]) == 2


def test_admin_index_has_expiring_banner_hook(admin_client):
    html = admin_client.get("/").get_data(as_text=True)
    assert 'data-xui-expiring-banner="1"' in html
    assert 'data-xui-expiry-status="1"' in html
    assert ">Expiry</span>" in html
    assert "/xui/expiring-week" in html
    assert "Open Expiring (7d)" in html


def test_expiring_week_zero_counts_when_empty(admin_client, monkeypatch):
    class FakeXUI:
        def verify_session(self):
            return True

        def get_credits(self):
            return 9

        def get_lines_expiring_within(self, days=7, include_recently_expired_days=3):
            return []

    monkeypatch.setattr(app_module, "get_verified_xui_client", lambda conn: FakeXUI())
    data = admin_client.get("/xui/expiring-week").get_json()
    assert data["count_3d"] == 0
    assert data["count_7d"] == 0


def test_staff_index_has_no_expiring_banner_hook(staff_client):
    html = staff_client.get("/").get_data(as_text=True)
    assert 'data-xui-expiring-banner="1"' not in html
