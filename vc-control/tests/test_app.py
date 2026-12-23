import errno
import re
import sqlite3
import sys
import time

import pytest

from vccontrol.__main__ import running_scheme
from vccontrol.adapters import offline_hint
from vccontrol.config import Settings

from .conftest import PASSWORD, RunningApp, wait_for


def add_user(admin, role):
    admin.post("/users", action="add", username=role, password=PASSWORD, role=role)
    return admin.app.client(role)


def audit(app):
    with sqlite3.connect(app.settings.db_file) as db:
        return db.execute("SELECT username, action, target, result, detail FROM audit ORDER BY id").fetchall()


def test_add_device_encrypts_and_hides_the_password(app, admin, simulate):
    device = simulate("x32-zoom", password="very-secret-device-pass")
    page = admin.add(device)
    assert "was added" in page.text
    assert "Online" in page.text and "Studio X32" in page.text and "TC10" in page.text
    assert device.password not in page.text + admin.get("/devices/1/edit").text
    app.stop()
    stored = b"".join(path.read_bytes() for path in app.settings.data_dir.iterdir() if path.is_file())
    assert device.password.encode() not in stored
    assert device.password not in str(audit(app))


def test_x30_on_older_software_works_without_the_newer_calls(admin, simulate):
    page = admin.add(simulate("x30-zoom")).text
    assert "Online" in page and "TC8" in page
    assert "Change on the device" not in page
    assert "only from VideoOS 5.0" in page


def test_wrong_password_is_tried_once_and_not_saved(admin, simulate):
    device = simulate()
    reply = admin.post("/devices/new", kind="poly", name="Room", host="127.0.0.1", port=str(device.port),
                       username="admin", password="wrong")
    assert "refused this username or password" in reply.text
    assert device.failed_log_ins == 1
    assert admin.get("/api/devices").json() == []


def test_refused_login_is_not_repeated_by_polling(admin, simulate):
    device = simulate()
    admin.add(device)
    device.password = "changed-elsewhere"
    device.sessions.clear()
    wait_for(lambda: admin.device()["state"] == "login_refused")
    time.sleep(3)
    assert device.failed_log_ins == 1


def test_reboot_shows_restarting_then_online(admin, simulate):
    device = simulate()
    admin.add(device)
    reply = admin.post("/devices/1/action", action="reboot")
    assert "Reboot accepted" in reply.text
    assert device.reboots == 1
    wait_for(lambda: admin.device()["state"] == "restarting")
    wait_for(lambda: admin.device()["state"] == "online", 40)
    assert device.reboots == 1


def test_group_mute_changes_every_device_in_the_group_only(app, admin, simulate):
    devices = [simulate("x30-zoom"), simulate("x32-meet"), simulate("x32-zoom")]
    for number, device in enumerate(devices):
        admin.add(device, f"Room {number}", groups="Floor 1" if number < 2 else "Floor 2")
    page = admin.post("/bulk", action="mute", scope="group", group="1")
    wait_for(lambda: "Finished" in admin.http.get(page.url).text)
    assert [device.muted for device in devices] == [True, True, False]
    assert sorted(row[2] for row in audit(app) if row[1] == "bulk_mute") == ["Room 0", "Room 1"]


def test_mute_that_the_device_ignores_is_reported_as_failed(admin, simulate):
    device = simulate()
    admin.add(device)
    device.refuse_mute = True
    assert "did not change" in admin.post("/devices/1/action", action="mute").text


def test_bulk_reboot_asks_first_and_skips_a_device_in_a_meeting(admin, simulate):
    device = simulate("x32-zoom", in_meeting=True)
    admin.add(device)
    page = admin.post("/bulk", action="reboot", device="1")
    assert "can end a meeting" in page.text and device.reboots == 0
    page = admin.post("/bulk", action="reboot", device="1", confirmed="yes")
    assert "Skipped" in wait_for(lambda: "Finished" in (r := admin.http.get(page.url)).text and r).text
    assert device.reboots == 0


def test_volume_is_offered_only_where_the_device_allows_it(admin, simulate):
    zoom, device_mode = simulate("x32-zoom"), simulate("x32-device")
    assert "Volume is not available" in admin.add(zoom, "Zoom").text
    assert 'value="volume"' in admin.add(device_mode, "Device mode").text
    assert "does not support" in admin.post("/devices/1/action", action="volume", value="10").text
    assert "Volume set to 10" in admin.post("/devices/2/action", action="volume", value="10").text
    assert device_mode.volume == 10


def test_password_change_is_confirmed_with_a_new_sign_in(app, admin, simulate):
    device = simulate("x32-zoom")
    admin.add(device)
    page = admin.post("/devices/1/password", new="brand-new-secret", repeat="brand-new-secret")
    assert "Password changed" in page.text
    assert device.password == "brand-new-secret"
    assert admin.device()["state"] == "online"
    assert "brand-new-secret" not in str(audit(app))


def test_changed_certificate_stops_the_app_until_an_admin_approves(admin, simulate):
    device = simulate()
    admin.add(device)
    log_ins = device.log_ins
    device.stop()
    device._stop.clear()
    device.replace_certificate()
    device.start()
    wait_for(lambda: admin.device()["state"] == "cert_changed")
    assert device.log_ins == log_ins
    review = admin.post("/devices/1/trust").text
    presented = re.search(r'name="fingerprint" value="([^"]+)"', review).group(1)
    admin.post("/devices/1/trust", fingerprint=presented)
    wait_for(lambda: admin.device()["state"] == "online")


def test_roles(app, admin, simulate):
    device = simulate()
    admin.add(device)
    viewer, operator = add_user(admin, "viewer"), add_user(admin, "operator")
    assert viewer.post("/devices/1/action", action="mute").status_code == 403
    assert operator.post("/devices/1/action", action="mute").status_code == 200
    assert device.muted
    for client in (viewer, operator):
        for path in ("/devices/new", "/devices/import", "/users", "/audit", "/devices/1/edit"):
            assert client.get(path).status_code == 403
        for path in ("/devices/1/portal", "/devices/1/delete", "/devices/1/password", "/groups"):
            assert client.post(path, name="x").status_code == 403


def test_requests_from_other_pages_are_refused(app, admin):
    assert admin.http.post("/groups", data={"name": "x"}).status_code == 403
    assert admin.http.post("/groups", data={"name": "x", "csrf": admin.csrf},
                           headers={"Origin": "http://127.0.0.1:1"}).status_code == 403
    assert admin.http.get("/", headers={"Host": "attacker.example:1"}).status_code == 421
    assert app.state.db.groups() == []


def test_login_is_slowed_down_after_wrong_passwords(app):
    for _ in range(5):
        assert app.client(password="wrong").login.status_code == 401
    assert app.client().login.status_code == 429


def test_last_admin_cannot_be_removed(admin):
    assert "At least one active admin" in admin.post("/users", id="1", role="viewer").text


def test_csv_import(admin, simulate):
    good, wrong = simulate("x30-meet"), simulate("x32-meet")
    text = (
        "name,ip,username,password,port,app,groups\n"
        f'"Room, one",127.0.0.1,admin,{good.password},{good.port},meet,Floor 1;Meet\n'
        f"Room two,127.0.0.1,admin,wrong,{wrong.port},,\n"
        "Room three,not-an-ip,admin,x,443,,\n"
        "Room four,8.8.8.8,admin,x,443,,\n"
    )
    preview = admin.http.post("/devices/import", data={"csrf": admin.csrf}, files={"file": ("d.csv", text)}).text
    assert "2 of 4 lines" in preview and good.password not in preview
    done = admin.post("/devices/import", plan=re.search(r'name="plan" value="([^"]+)"', preview).group(1)).text
    assert done.count("Tested and added") == 1 and "refused this username" in done
    assert [item["app"] for item in admin.get("/api/devices").json()] == ["Google Meet"]


@pytest.mark.parametrize("kind", ["logitech", "lenovo", "lg", "generic", "poly-touch"])
def test_other_vendors_get_a_link_and_no_controls(admin, simulate, kind):
    device = simulate()
    reply = admin.post("/devices/new", kind=kind, name="Other", host="127.0.0.1", port=str(device.port))
    token = re.search(r'name="pending" value="([^"]+)"', reply.text).group(1)
    page = admin.post("/devices/new", pending=token).text
    assert "no controls for this device type" in page
    assert "Open device portal, signed in" not in page
    assert ("asks for the device login" in page) == (kind != "lenovo")


def test_after_sleep_old_results_are_dropped_and_checked_again(app, admin, simulate):
    device = simulate()
    admin.add(device)
    live = app.state.manager.live[1]
    live.checked = time.time() - 3600
    assert app.state.manager.shown_state(1) == "checking"
    device.stop()
    wait_for(lambda: admin.device()["state"] == "offline")


def test_data_is_kept_between_runs(tmp_path, monkeypatch, simulate):
    monkeypatch.setenv("VCC_ADMIN_PASSWORD", PASSWORD)
    device = simulate()
    first = RunningApp(tmp_path)
    first.client().add(device)
    first.stop()
    second = RunningApp(tmp_path)
    try:
        client = second.client()
        wait_for(lambda: client.device()["state"] == "online")
    finally:
        second.stop()


def test_default_is_this_computer_only_and_network_access_uses_https(tmp_path, monkeypatch, app):
    assert app.settings.bind == "127.0.0.1" and app.url.startswith("http://")
    monkeypatch.setenv("VCC_ADMIN_PASSWORD", PASSWORD)
    shared = RunningApp(tmp_path / "lan", lan=True)
    try:
        login = shared.client().http.post("/login", data={"username": "admin", "password": PASSWORD},
                                          follow_redirects=False)
        assert shared.url.startswith("https://")
        assert "Secure" in login.headers["set-cookie"] and "HttpOnly" in login.headers["set-cookie"]
    finally:
        shared.stop()


def test_stop_button_is_for_admins(app, admin):
    stopped = []
    app.state.stop = lambda: stopped.append(True)
    assert add_user(admin, "operator").post("/stop").status_code == 403
    assert "has stopped" in admin.post("/stop").text
    wait_for(lambda: stopped)


def test_blocked_local_network_on_a_mac_is_explained(monkeypatch):
    blocked = OSError(errno.EHOSTUNREACH, "No route to host")
    wrapped = RuntimeError("connection failed")
    wrapped.__cause__ = blocked
    monkeypatch.setattr(sys, "platform", "darwin")
    assert "Local Network" in offline_hint(wrapped)
    assert offline_hint(TimeoutError()) == ""
    monkeypatch.setattr(sys, "platform", "linux")
    assert offline_hint(wrapped) == ""


def test_a_second_start_finds_the_running_app(app):
    other = Settings(data_dir=app.settings.data_dir, port=app.settings.port, lan=True)
    assert running_scheme(other) == "http"


def test_own_certificate_needs_both_files(tmp_path):
    with pytest.raises(ValueError, match="together"):
        Settings(data_dir=tmp_path, cert_key_file=tmp_path / "own.pem")


@pytest.mark.skipif(sys.platform == "win32", reason="Windows protects the user's folder instead")
def test_only_this_user_can_read_the_data(app):
    files = list(app.settings.data_dir.glob("vccontrol.db*")) + [app.settings.key_file]
    assert len(files) > 2 and all(file.stat().st_mode & 0o077 == 0 for file in files)
