import time
from datetime import datetime, timedelta

import numpy as np

from aiphone import asterisk, audio
from aiphone.scheduler import next_run


def test_ulaw_roundtrip_is_close():
    t = np.arange(800) / 8000
    pcm = (np.sin(2 * np.pi * 440 * t) * 12000).astype("<i2").tobytes()
    back = np.frombuffer(audio.ulaw_to_pcm16(audio.pcm16_to_ulaw(pcm)), dtype="<i2")
    orig = np.frombuffer(pcm, dtype="<i2")
    assert len(back) == len(orig)
    assert np.max(np.abs(back.astype(int) - orig.astype(int))) < 600


def test_ulaw_matches_known_values():
    # 0 encodes to 0xFF, full-scale negative to 0x00
    assert audio.pcm16_to_ulaw(b"\x00\x00") == b"\xff"
    assert audio.pcm16_to_ulaw(np.array([-32768], "<i2").tobytes()) == b"\x00"


def test_resample_length():
    pcm = b"\x00\x00" * 2400  # 100 ms at 24 kHz
    assert len(audio.resample_pcm16(pcm, 24000, 8000)) == 800 * 2


def test_render_pjsip_only_enabled_lines():
    settings = {"sip_port": 5060, "codecs": "ulaw,alaw", "lines": [
        {"id": "line1", "username": "line1", "password": "pw1", "enabled": True},
        {"id": "line2", "username": "line2", "password": "pw2", "enabled": False}]}
    conf = asterisk.render_pjsip(settings)
    assert "[line1]" in conf and "password=pw1" in conf
    assert "line2" not in conf


def test_render_extensions_has_profiles_and_echo():
    profiles = [{"name": "Claude", "extension": "1", "enabled": True},
                {"name": "Off", "extension": "5", "enabled": False}]
    conf = asterisk.render_extensions({"echo_test_extension": "600"}, profiles, 8080)
    assert "exten => 1,1" in conf
    assert "exten => 5,1" not in conf
    assert "exten => 600,1" in conf
    assert "AudioSocket(${AIPHONE_UUID},127.0.0.1:9092)" in conf
    assert "127.0.0.1:8080/internal/call/new" in conf


def test_next_run_daily_and_weekly():
    now = time.time()
    daily = {"kind": "daily", "at_time": datetime.fromtimestamp(now + 120).strftime("%H:%M")}
    nr = next_run(daily, after=now)
    assert nr is not None and 0 < nr - now <= 180
    tomorrow = (datetime.now() + timedelta(days=1)).weekday()
    weekly = {"kind": "weekly", "at_time": "07:30", "weekdays": str(tomorrow)}
    nr = next_run(weekly, after=now)
    assert datetime.fromtimestamp(nr).weekday() == tomorrow


def test_next_run_once_in_past_is_none():
    past = (datetime.now() - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")
    assert next_run({"kind": "once", "at_datetime": past}) is None
    future = (datetime.now() + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")
    assert next_run({"kind": "once", "at_datetime": future}) is not None


def test_trunk_and_speed_dials():
    settings = {
        "sip_port": 5060, "codecs": "ulaw", "lines": [], "echo_test_extension": "600",
        "trunk": {"enabled": True, "host": "sip.cheapconnect.net", "port": 5060,
                  "username": "31201234567", "password": "pw", "dial_timeout": 45},
        "speed_dials": [
            {"digits": "5", "name": "Mobile", "number": "06-1234 5678", "enabled": True},
            {"digits": "1", "name": "Clash", "number": "0611111111", "enabled": True},
            {"digits": "7", "name": "Off", "number": "0622222222", "enabled": False},
        ],
    }
    pjsip = asterisk.render_pjsip(settings)
    assert "server_uri=sip:sip.cheapconnect.net:5060" in pjsip
    assert "client_uri=sip:31201234567@sip.cheapconnect.net" in pjsip
    assert "context=aiphone-trunk-in" in pjsip
    profiles = [{"name": "Claude", "extension": "1", "enabled": True}]
    ext = asterisk.render_extensions(settings, profiles, 8080)
    assert "Dial(PJSIP/0612345678@trunk,45,U(aiphone-dial-answered^${AIPHONE_DIAL}))" in ext
    assert "/internal/dial/start?digits=5" in ext and "hangup_handler_push" in ext
    assert "0611111111" not in ext  # extension 1 belongs to an AI profile
    assert "0622222222" not in ext  # disabled
    # Without a password the trunk is not generated and speed dials are inactive.
    settings["trunk"]["password"] = ""
    assert "trunk" not in asterisk.render_pjsip(settings).split("[transport-udp]")[1]
    assert "@trunk" not in asterisk.render_extensions(settings, profiles, 8080)


def test_update_log_status_ignores_previous_run(tmp_path, monkeypatch):
    import os
    from aiphone import updater
    log = tmp_path / "update.log"
    monkeypatch.setattr(updater, "UPDATE_LOG", log)
    log.write_text("Update started\nUpdate finished 2026-11-01\n")
    old = time.time() - 3600
    os.utime(log, (old, old))
    # A new update was just requested; the old log must not count as finished.
    s = updater.log_status(time.time())
    assert s["waiting"] and not s["finished"] and s["log"] == ""
    log.write_text("Update started\nDownloading\n")
    s = updater.log_status(time.time() - 5)
    assert not s["waiting"] and not s["finished"] and "Downloading" in s["log"]
    log.write_text("Update started\nError: the update failed (line 9).\n")
    assert updater.log_status(time.time() - 5)["failed"]
    log.write_text("Update started\nUpdate finished\n")
    assert updater.log_status(time.time() - 5)["finished"]


def test_speed_dial_calls_are_logged(tmp_path):
    from aiphone.db import Database
    from aiphone.manager import CallManager
    db = Database(tmp_path / "t.db")
    db.set("speed_dials", [{"digits": "5", "name": "Mobile", "number": "06-1234 5678",
                            "enabled": True}])
    m = CallManager(db)
    uid = m.speed_dial_started("5", "line1")
    c = db.call(uid)
    assert c["direction"] == "speed-dial" and c["status"] == "ringing"
    assert c["profile"] == "5 → Mobile (0612345678)" and c["line"] == "line1"
    m.speed_dial_answered(uid)
    assert db.call(uid)["status"] == "active"
    m.speed_dial_ended(uid, "ANSWER", "42")
    c = db.call(uid)
    assert c["status"] == "completed" and 41 <= c["ended"] - c["answered"] <= 43
    for status, expect in (("BUSY", "failed"), ("NOANSWER", "no-answer"),
                           ("CANCEL", "no-answer"), ("CHANUNAVAIL", "failed")):
        uid = m.speed_dial_started("5", "line1")
        m.speed_dial_ended(uid, status, "", "17")
        assert db.call(uid)["status"] == expect, status


def test_incoming_sip_calls_ring_the_phone(tmp_path):
    from aiphone.db import Database
    from aiphone.manager import CallManager
    base = {"lines": [{"id": "line1", "username": "line1", "enabled": True},
                      {"id": "line2", "username": "line2", "enabled": True}],
            "trunk": {"enabled": True, "host": "sip.example.net", "username": "u",
                      "password": "p", "incoming": "off"}, "ring_timeout": 25}
    ext = asterisk.render_extensions(base, [], 8080)
    assert "[aiphone-trunk-in]" in ext and "Hangup(21)" in ext.split("[aiphone-trunk-in]")[1]
    base["trunk"]["incoming"] = "line2"
    inc = asterisk.render_extensions(base, [], 8080).split("[aiphone-trunk-in]")[1]
    assert "Dial(PJSIP/line2,25,U(aiphone-dial-answered^${AIPHONE_DIAL}))" in inc
    assert "/internal/incoming/start?from=" in inc and "Hangup(21)" not in inc
    base["trunk"]["incoming"] = "all"
    assert "Dial(PJSIP/line1&PJSIP/line2,25" in asterisk.render_extensions(base, [], 8080)
    base["trunk"]["password"] = ""  # SIP account not configured: refuse
    assert "Dial(PJSIP/line1&" not in asterisk.render_extensions(base, [], 8080)

    db = Database(tmp_path / "t.db")
    m = CallManager(db)
    uid = m.incoming_sip_started("+31612345678", "Mum")
    c = db.call(uid)
    assert c["direction"] == "incoming-sip" and c["profile"] == "Mum (+31612345678)"
    m.speed_dial_answered(uid)
    m.speed_dial_ended(uid, "ANSWER", "30", "16", "line1")
    c = db.call(uid)
    assert c["status"] == "completed" and c["line"] == "line1"
    uid = m.incoming_sip_started("0201234567")
    m.speed_dial_ended(uid, "NOANSWER")
    assert (db.call(uid)["status"], db.call(uid)["reason"]) == ("no-answer", "nobody answered")


def test_copy_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("AIPHONE_ASTERISK_DIR", str(tmp_path / "ast"))
    from fastapi.testclient import TestClient
    from aiphone.db import Database
    from aiphone.manager import CallManager
    from aiphone.scheduler import Scheduler
    from aiphone.web.app import create_app, hash_password
    db = Database(tmp_path / "t.db")
    db.set("admin_password_hash", hash_password("password1"))
    m = CallManager(db)
    c = TestClient(create_app(db, m, Scheduler(db, m)))
    c.post("/login", data={"password": "password1"})
    src = db.profile_by_extension("1")
    page = c.get(f"/profiles/new?copy={src['id']}").text
    assert 'value="Claude (copy)"' in page and 'value="3"' in page  # 2 is taken
    assert "A copy of" in page and 'action="/profiles/new"' in page
    assert len(db.profiles()) == 3  # nothing is created until Save
    assert f"/profiles/new?copy={src['id']}" in c.get("/profiles").text


def test_internal_calls_between_phone_ports(tmp_path):
    from aiphone.db import Database
    from aiphone.manager import CallManager
    settings = {"ring_timeout": 30, "lines": [
        {"id": "line1", "label": "Kitchen", "username": "line1", "enabled": True},
        {"id": "line2", "label": "Study", "username": "line2", "enabled": True},
        {"id": "line3", "label": "Off", "username": "line3", "enabled": False}]}
    ext = asterisk.render_extensions(settings, [], 8080)
    phones = ext.split("[aiphone-phones]")[1].split("[aiphone-outbound]")[0]
    assert "exten => #1,1,NoOp(Internal call to Kitchen)" in phones
    assert "exten => #2,1," in phones and "#3" not in phones
    assert "Dial(PJSIP/line2,30,U(aiphone-dial-answered^${AIPHONE_DIAL}))" in phones
    assert '"${CHANNEL(endpoint)}" = "line1"]?busy' in phones
    assert "/internal/internal-call/start?to=line2" in phones
    # A profile already using #1 keeps it.
    taken = asterisk.render_extensions(
        settings, [{"name": "AI", "extension": "#1", "enabled": True}], 8080)
    assert "Internal call to Kitchen" not in taken and "Internal call to Study" in taken
    # Port numbers follow the position on the page, not the enabled count.
    settings["lines"][0]["enabled"] = False
    assert [(n, num) for n, num, _ in asterisk.internal_numbers(settings)] == [(2, "#2")]
    # A port can be given its own number, e.g. just 2.
    settings["lines"][1]["number"] = "2"
    phones = asterisk.render_extensions(settings, [], 8080)
    assert "exten => 2,1,NoOp(Internal call to Study)" in phones and "exten => #2," not in phones

    db = Database(tmp_path / "t.db")
    db.set("lines", settings["lines"])
    m = CallManager(db)
    uid = m.internal_call_started("line2", "line1")
    c = db.call(uid)
    assert c["direction"] == "internal" and c["profile"] == "2 → Study"
    assert c["line"] == "line1" and c["status"] == "ringing"
    m.speed_dial_answered(uid)
    m.speed_dial_ended(uid, "ANSWER", "12", "16", "line2")
    c = db.call(uid)
    assert c["status"] == "completed" and c["line"] == "line1"
    uid = m.internal_call_started("line2", "line1")
    m.speed_dial_ended(uid, "BUSY")
    assert db.call(uid)["reason"] == "the other phone was busy"


def test_port_numbers_on_the_phone_page(tmp_path, monkeypatch):
    monkeypatch.setenv("AIPHONE_ASTERISK_DIR", str(tmp_path / "ast"))
    from fastapi.testclient import TestClient
    from aiphone.db import Database
    from aiphone.manager import CallManager
    from aiphone.scheduler import Scheduler
    from aiphone.web.app import create_app, hash_password
    db = Database(tmp_path / "t.db")
    db.set("admin_password_hash", hash_password("password1"))
    m = CallManager(db)
    c = TestClient(create_app(db, m, Scheduler(db, m)))
    c.post("/login", data={"password": "password1"})
    lines = db.get("lines")
    form = {"echo_test_extension": "600", "default_extension": "100"}
    for l in lines:
        form.update({f"{l['id']}_enabled": "on", f"{l['id']}_label": l["label"],
                     f"{l['id']}_username": l["username"], f"{l['id']}_password": l["password"]})
    page = c.get("/phone").text
    assert 'name="line2_number" value="#2"' in page and "Use # as Dial Key" in page
    # 1 and 2 are the Claude and ChatGPT profiles: refused, the ports keep #1 and #2.
    page = c.post("/phone", data={**form, "line1_number": "1", "line2_number": "2"}).text
    assert "already used by AI profile" in page
    assert [asterisk.port_number(i, l) for i, l in enumerate(db.get("lines"), 1)] == ["#1", "#2"]
    for ext in ("1", "2"):  # move the profiles out of the way
        p = db.profile_by_extension(ext)
        db.save_profile(p["id"], p["name"], str(int(ext) + 2), p["provider"], True, p["config"])
    c.post("/phone", data={**form, "line1_number": "1", "line2_number": "2"})
    assert [l["number"] for l in db.get("lines")] == ["1", "2"]
    page = c.get("/phone").text
    assert "<code>2</code></td><td>Phone port 2" in page and "Use # as Dial Key</th><td>No" not in page
    # Now a profile cannot take 2.
    p = db.profile_by_extension("3")
    page = c.post(f"/profiles/{p['id']}", data={"provider": p["provider"], "name": "x",
                                               "extension": "2"}).text
    assert "rings phone port" in page and db.profile_by_extension("3")
    conf = asterisk.render_extensions(db.all_settings(), db.profiles(), 8080)
    assert "exten => 2,1,NoOp(Internal call to Phone port 2)" in conf


def test_schedules_list_shows_the_phone(tmp_path, monkeypatch):
    monkeypatch.setenv("AIPHONE_ASTERISK_DIR", str(tmp_path / "ast"))
    from fastapi.testclient import TestClient
    from aiphone.db import Database
    from aiphone.manager import CallManager
    from aiphone.scheduler import Scheduler
    from aiphone.web.app import create_app, hash_password
    db = Database(tmp_path / "t.db")
    db.set("admin_password_hash", hash_password("password1"))
    lines = db.get("lines")
    lines[1]["label"] = "Bedroom"
    db.set("lines", lines)
    db.save_schedule(None, {"name": "Wake up", "enabled": True, "kind": "daily",
                            "at_time": "07:00", "weekdays": "",
                            "call": {"line": "line2", "mode": "message", "text": "Up!"}})
    m = CallManager(db)
    c = TestClient(create_app(db, m, Scheduler(db, m)))
    c.post("/login", data={"password": "password1"})
    page = c.get("/outbound").text
    assert "<th>Phone</th>" in page
    assert '<td>Bedroom <span class="pill">off</span></td>' in page  # port 2 is off
