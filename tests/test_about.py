"""System → About build identity."""


def test_about_admin_ok(admin_client, monkeypatch):
    monkeypatch.setenv("OPENSHIFT_BUILD_COMMIT", "abcdef0123456789deadbeef")
    monkeypatch.setenv("OPENSHIFT_BUILD_REFERENCE", "main")
    monkeypatch.setenv("OPENSHIFT_BUILD_NAME", "subscriber-manager-9")
    resp = admin_client.get("/about")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["commit_short"] == "abcdef012345"
    assert data["ref"] == "main"
    assert data["build_name"] == "subscriber-manager-9"
    assert data["app"] == "Subscriber Manager"


def test_about_staff_forbidden(staff_client):
    assert staff_client.get("/about").status_code == 403


def test_admin_nav_has_about(admin_client):
    html = admin_client.get("/").get_data(as_text=True)
    assert "openAboutModal" in html
    assert ">About<" in html or "About" in html
