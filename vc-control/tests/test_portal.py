import httpx
import pytest

from vccontrol.adapters import Target
from vccontrol.portal import _rewrite

from .conftest import PASSWORD, RunningApp, wait_for


def open_portal(client):
    reply = client.http.post("/devices/1/portal", data={"csrf": client.csrf}, follow_redirects=False)
    assert reply.status_code == 303, reply.text
    return reply.headers["location"]


def browser():
    return httpx.Client(follow_redirects=True, verify=False, trust_env=False, timeout=20)


@pytest.mark.parametrize("lan", [False, True])
def test_admin_reaches_the_signed_in_page_without_seeing_a_secret(tmp_path, monkeypatch, simulate, lan):
    monkeypatch.setenv("VCC_ADMIN_PASSWORD", PASSWORD)
    app = RunningApp(tmp_path, lan=lan)
    try:
        device = simulate()
        admin = app.client()
        admin.add(device)
        url = open_portal(admin)
        assert device.password not in url
        with browser() as tab:
            page = tab.get(url)
            assert "Signed in as" in page.text
            assert f"127.0.0.1:{device.port}" not in page.text
            assert "strict-transport-security" not in page.headers
            assert all(token not in str(tab.cookies.jar) + page.text for token in device.sessions)
            origin = f"{page.url.scheme}://{page.url.host}:{page.url.port}"
            changed = tab.post(f"{origin}/rest/audio/muted", json=True, headers={"Origin": origin})
            assert changed.status_code == 204 and device.muted
            foreign = tab.post(f"{origin}/rest/audio/muted", json=False, headers={"Origin": app.url})
            assert foreign.status_code == 403 and device.muted
        with browser() as other:
            assert "already used" in other.get(url).text
            assert "another session" in other.get(origin).text
        actions = [row["action"] for row in app.state.db.all("SELECT action FROM audit")]
        assert "portal_open" in actions
    finally:
        app.stop()


def test_portal_closes_when_the_admin_signs_out(app, admin, simulate):
    device = simulate()
    admin.add(device)
    with browser() as tab:
        page = tab.get(open_portal(admin))
        assert "Signed in as" in page.text
        admin.post("/logout")
        assert "is closed" in tab.get(page.url).text
    wait_for(lambda: not app.state.gateway.open)
    row = app.state.db.one("SELECT detail FROM audit WHERE action = 'portal_close'")
    assert row["detail"] == "signed out of the app"


def test_closing_one_page_keeps_the_others(app, admin, simulate):
    admin.add(simulate())
    second = app.client()
    with browser() as tab, browser() as other:
        page, kept = tab.get(open_portal(admin)), other.get(open_portal(second))
        admin.post("/devices/1/portal/close", port=str(page.url.port))
        assert "is closed" in tab.get(page.url).text
        assert "Signed in as" in other.get(kept.url).text


@pytest.mark.parametrize("port, link, expected", [
    (443, "https://192.168.1.2", "http://own:1"),
    (443, "https://192.168.1.2/a", "http://own:1/a"),
    (443, "https://192.168.1.2:443?a", "http://own:1?a"),
    (443, "wss://192.168.1.2", "ws://own:1"),
    (443, "https://192.168.1.20/", "https://192.168.1.20/"),
    (443, "https://192.168.1.2:8080/", "https://192.168.1.2:8080/"),
    (9441, "https://192.168.1.2:9441", "http://own:1"),
    (9441, "https://192.168.1.2/", "https://192.168.1.2/"),
])
def test_links_to_the_device_point_to_the_app(port, link, expected):
    target = Target("192.168.1.2", port, "https", "admin", "", None, "")
    assert _rewrite(f'<a href="{link}">', target, "http://own:1") == f'<a href="{expected}">'
