"""Robot Dial: missions, phonebook, the dialer and its safeguards."""

import asyncio
import json
import time
from datetime import datetime
from types import SimpleNamespace

from aiphone import robotdial
from aiphone.db import Database
from aiphone.manager import CallManager, apply_request_config
from aiphone.providers.claude_pipeline import ClaudePipelineProvider
from aiphone.providers.openai_realtime import OpenAIRealtimeProvider

ALWAYS = {"days": "0,1,2,3,4,5,6", "start": "00:00", "end": "23:59", "max_per_hour": 20,
          "pause_seconds": 5, "max_attempts": 2, "retry_minutes": 30, "ring_seconds": 25}


class FakeAMI:
    def __init__(self):
        self.actions = []

    async def action(self, name, **fields):
        self.actions.append((name, fields))
        return {"Response": "Success"}


def make_db(tmp_path):
    db = Database(tmp_path / "t.db")
    trunk = dict(db.get("trunk"))
    trunk.update(enabled=True, host="sip.example.net", username="31201234567", password="pw")
    db.set("trunk", trunk)
    db.set("robot_dial", ALWAYS)
    return db


def make_mission(db, **over):
    claude = db.profile_by_extension("1")
    cfg = {"goal": "Confirm the appointment on Thursday at 10:00.",
           "on_behalf_of": "Richard of Anykey", "caller_name": "Sam", "language": "nl",
           "profile_id": claude["id"], "model": "claude-sonnet-5-5",
           "voice": "aura-2-test-nl", "collect": "confirmed, new time", **over}
    return robotdial.save_mission(db, None, "Appointments", cfg)


def make_dialer(db):
    m = CallManager(db)
    ami = FakeAMI()

    async def fake_ami():
        return ami
    m.ami = fake_ami
    return robotdial.RobotDialer(db, m), m, ami


def test_prompt_has_the_safeguards():
    m = {**robotdial.DEFAULT_MISSION, "goal": "Invite them to the party",
         "on_behalf_of": "Richard", "caller_name": "Sam", "language": "nl"}
    text = robotdial.build_instructions(m, {"name": "Jan", "company": "Bakkerij",
                                            "notes": "Prefers mornings"})
    assert "You are Sam, a digital (AI) assistant making a phone call on behalf of Richard" in text
    assert "de digitale assistent van Richard" in text and "Never claim" in text
    assert "You are calling Jan (Bakkerij)" in text and "Prefers mornings" in text
    assert "Speak Dutch" in text
    assert "opt_out" in text and "report_outcome" in text
    assert "do not want to be called again" in text  # opening mentions opt-out
    m["introduce_as_assistant"] = False
    plain = robotdial.build_instructions(m, {"name": "Jan"})
    assert "digitale assistent" not in plain and "met Sam van Richard" in plain
    assert "Never claim" in plain  # still honest when asked
    assert "digital assistant" not in robotdial.opening_text(m, {"name": "Jan"})
    m["mention_opt_out"] = False
    assert "In your opening, also mention" not in robotdial.build_instructions(m, {"name": "J"})


def test_import_contacts(tmp_path):
    db = make_db(tmp_path)
    added, problems = robotdial.import_contacts(
        db, "name;number;company\nJan Jansen;06 1234 5678;Bakkerij\n"
            "+31201234567;Piet\nJan dubbel;0612345678\nNobody;abc\n")
    assert added == 2 and problems == ["line 5: no phone number"]
    people = {c["name"]: c for c in robotdial.contacts(db)}
    assert people["Jan Jansen"]["number"] == "0612345678"
    assert people["Jan Jansen"]["company"] == "Bakkerij"
    assert people["Piet"]["number"] == "+31201234567"


def test_run_calls_one_by_one_and_records_outcome(tmp_path):
    db = make_db(tmp_path)
    mid = make_mission(db)
    a = robotdial.save_contact(db, None, "Jan", "0612345678", notes="Prefers mornings")
    b = robotdial.save_contact(db, None, "Piet", "0687654321")
    dnc = robotdial.save_contact(db, None, "Klaas", "0611111111", do_not_call=True)
    run_id = robotdial.create_run(db, mid, [a, b, dnc])
    statuses = {t["name"]: t["status"] for t in robotdial.targets(db, run_id)}
    assert statuses == {"Jan": "pending", "Piet": "pending", "Klaas": "skipped"}

    dialer, manager, ami = make_dialer(db)
    now = time.time()
    uid = asyncio.run(dialer.tick(now))
    assert uid
    name, fields = ami.actions[-1]
    assert name == "Originate" and fields["Channel"] == "PJSIP/0612345678@trunk"
    assert fields["Timeout"] == "25000" and "<31201234567>" in fields["CallerID"]
    call = db.call(uid)
    assert call["direction"] == "robot-dial" and call["line"] == "sip"
    assert call["profile"] == "Appointments → Jan (0612345678)"
    req = call["request"]
    assert req["mode"] == "mission" and "Prefers mornings" in req["instructions"]
    assert req["config"]["model"] == "claude-sonnet-5-5"
    assert req["config"]["language"] == "nl" and req["config"]["tts_voice"] == "aura-2-test-nl"
    assert req["config"]["allow_schedules"] is False

    # Only one call at a time.
    assert asyncio.run(dialer.tick(now + 60)) is None

    # The AI reports the outcome during the call.
    info = manager.pending[uid][0]
    fake_call = SimpleNamespace(db=db, info=info, transcript=[],
                                add_transcript=lambda r, t: fake_call.transcript.append(t))
    out = robotdial.run_tool(fake_call, "report_outcome", {
        "outcome": "success", "summary": "Confirmed Thursday 10:00.",
        "collected": {"confirmed": "yes"}})
    assert out == {"ok": True}
    db.update_call(uid, status="completed", answered=now + 5, ended=now + 60)

    uid2 = asyncio.run(dialer.tick(now + 70))
    jan = robotdial.targets(db, run_id)[0]
    assert (jan["status"], jan["outcome"], jan["attempts"]) == ("done", "success", 1)
    assert jan["details"] == {"confirmed": "yes"} and jan["calls"] == [uid]
    assert uid2 and ami.actions[-1][1]["Channel"] == "PJSIP/0687654321@trunk"

    # Piet doesn't answer: tried again after the retry wait, then given up.
    db.update_call(uid2, status="no-answer", reason="no answer", ended=now + 100)
    assert asyncio.run(dialer.tick(now + 110)) is None
    piet = {t["name"]: t for t in robotdial.targets(db, run_id)}["Piet"]
    assert piet["status"] == "pending" and piet["next_try"] >= now + 110 + 30 * 60 - 1
    uid3 = asyncio.run(dialer.tick(now + 110 + 31 * 60))
    assert uid3
    db.update_call(uid3, status="no-answer", reason="no answer", ended=now + 2000)
    asyncio.run(dialer.tick(now + 2010))
    piet = {t["name"]: t for t in robotdial.targets(db, run_id)}["Piet"]
    assert (piet["status"], piet["attempts"]) == ("no-answer", 2)
    assert robotdial.run(db, run_id)["status"] == "finished"
    csv_text = robotdial.results_csv(db, run_id)
    assert "Jan,0612345678,done,1,Mission achieved,Confirmed Thursday 10:00.,yes" in csv_text


def test_calling_hours_rate_limit_and_no_trunk(tmp_path):
    db = make_db(tmp_path)
    mid = make_mission(db)
    a = robotdial.save_contact(db, None, "Jan", "0612345678")
    robotdial.create_run(db, mid, [a])
    dialer, manager, ami = make_dialer(db)
    monday_night = datetime(2026, 12, 14, 22, 0).timestamp()
    db.set("robot_dial", {**ALWAYS, "days": "0,1,2,3,4", "start": "09:00", "end": "20:00"})
    assert asyncio.run(dialer.tick(monday_night)) is None
    assert "Outside calling hours" in dialer.status
    sunday = datetime(2026, 12, 13, 12, 0).timestamp()
    assert asyncio.run(dialer.tick(sunday)) is None
    assert robotdial.in_calling_hours(db.get("robot_dial"), datetime(2026, 12, 14, 9, 0))
    assert not robotdial.in_calling_hours(db.get("robot_dial"), datetime(2026, 12, 14, 20, 0))

    db.set("robot_dial", {**ALWAYS, "max_per_hour": 1})
    db.create_call("x", "robot-dial", status="completed", started=time.time() - 60)
    assert asyncio.run(dialer.tick()) is None and "per hour" in dialer.status

    db.set("robot_dial", ALWAYS)
    trunk = dict(db.get("trunk"), enabled=False)
    db.set("trunk", trunk)
    assert asyncio.run(dialer.tick()) is None and "SIP account" in dialer.status
    assert ami.actions == []


def test_opt_out_puts_number_on_do_not_call(tmp_path):
    db = make_db(tmp_path)
    mid = make_mission(db)
    a = robotdial.save_contact(db, None, "Jan", "0612345678")
    run1 = robotdial.create_run(db, mid, [a])
    run2 = robotdial.create_run(db, mid, [a])
    dialer, manager, ami = make_dialer(db)
    uid = asyncio.run(dialer.tick(time.time()))
    info = manager.pending[uid][0]
    fake_call = SimpleNamespace(db=db, info=info, add_transcript=lambda r, t: None)
    assert robotdial.run_tool(fake_call, "opt_out", {})["ok"]
    assert robotdial.contact(db, a)["do_not_call"]
    assert robotdial.targets(db, run2)[0]["status"] == "skipped"
    # A later report keeps the opt-out.
    robotdial.run_tool(fake_call, "report_outcome", {"outcome": "not_interested",
                                                     "summary": "No thanks."})
    assert robotdial.targets(db, run1)[0]["outcome"] == "opted_out"
    # Contacts on the list are never called, also when added to a new run.
    run3 = robotdial.create_run(db, mid, [a])
    assert robotdial.targets(db, run3)[0]["status"] == "skipped"


def test_providers_get_mission_tools_and_prompt(tmp_path):
    db = make_db(tmp_path)
    mid = make_mission(db)
    a = robotdial.save_contact(db, None, "Jan", "0612345678")
    robotdial.create_run(db, mid, [a])
    dialer, manager, ami = make_dialer(db)
    uid = asyncio.run(dialer.tick(time.time()))
    info = manager.pending[uid][0]
    assert info.profile["config"]["model"] == "claude-sonnet-5-5"
    # The profile is reloaded when the call connects; the overrides stay.
    again = apply_request_config(db.profile(info.profile["id"]), info.request)
    assert again["config"]["language"] == "nl"

    from aiphone.call import CallSession
    from aiphone.providers import create_provider
    session = SimpleNamespace(info=info, db=db, settings={**db.all_settings(),
                                                          "openai_api_key": "x"})
    session.config = info.profile["config"]
    opening = CallSession.opening(session)
    assert opening.kind == "prompt" and "digital assistant of Richard of Anykey" in opening.text

    claude = ClaudePipelineProvider(session)
    names = [t["name"] for t in claude._tools()]
    assert "report_outcome" in names and "opt_out" in names and "end_call" in names
    assert "schedule_call" not in names and "web_search" not in names
    assert "Richard of Anykey" in claude.instructions()
    assert "schedule" not in claude.instructions().lower()
    assert "error" in claude.run_tool("schedule_call", {"repeat": "once"})

    openai_profile = db.profile_by_extension("2")
    info.profile = apply_request_config(openai_profile, info.request)
    session.config = info.profile["config"]
    rt = OpenAIRealtimeProvider(session)
    tools = [t["name"] for t in rt._session_config("gpt-realtime")["tools"]]
    assert tools == ["end_call", "report_outcome", "opt_out"]


def test_robot_pages(tmp_path, monkeypatch):
    monkeypatch.setenv("AIPHONE_ASTERISK_DIR", str(tmp_path / "ast"))
    from fastapi.testclient import TestClient
    from aiphone.scheduler import Scheduler
    from aiphone.web.app import create_app, hash_password
    db = make_db(tmp_path)
    db.set("admin_password_hash", hash_password("password1"))
    m = CallManager(db)
    c = TestClient(create_app(db, m, Scheduler(db, m)))
    c.post("/login", data={"password": "password1"})
    assert "Robot Dial" in c.get("/robot").text
    claude = db.profile_by_extension("1")
    r = c.post("/robot/missions/new", data={
        "name": "Party", "goal": "Ask whether they come to the party on 20 December.",
        "on_behalf_of": "Richard", "caller_name": "Sam", "language": "nl",
        "profile_id": str(claude["id"]), "max_minutes": "4", "mention_opt_out": "on",
        "style": robotdial.STYLES[0]}, follow_redirects=False)
    assert r.status_code == 303
    mid = robotdial.missions(db)[0]["id"]
    assert robotdial.mission(db, mid)["config"]["max_minutes"] == 4
    assert "Speak Dutch" in c.get(f"/robot/missions/{mid}/prompt").text
    assert 'value="Party"' in c.get(f"/robot/missions/{mid}").text
    c.post("/robot/phonebook/import", data={"csv": "Jan, 0612345678\nPiet, 0687654321"})
    people = robotdial.contacts(db)
    assert len(people) == 2 and "Piet" in c.get("/robot/phonebook").text
    page = c.get(f"/robot/runs/new?mission={mid}").text
    assert "expect this call" in page
    # Without the consent tick nothing starts.
    c.post("/robot/runs", data={"mission_id": str(mid), "contact_ids": [str(people[0]["id"])]})
    assert robotdial.runs(db) == []
    r = c.post("/robot/runs", data={"mission_id": str(mid), "consent": "on",
                                    "contact_ids": [str(p["id"]) for p in people]},
               follow_redirects=False)
    run_id = int(r.headers["location"].rsplit("/", 1)[1])
    page = c.get(f"/robot/runs/{run_id}").text
    assert "Jan" in page and "Piet" in page and "waiting" in page
    c.post(f"/robot/runs/{run_id}/pause")
    assert robotdial.run(db, run_id)["status"] == "paused"
    c.post("/robot/rules", data={"days": ["0", "1"], "start": "10:00", "end": "18:00",
                                 "max_per_hour": "500", "pause_seconds": "30",
                                 "max_attempts": "2", "retry_minutes": "45",
                                 "ring_seconds": "30"})
    rules = db.get("robot_dial")
    assert rules["days"] == "0,1" and rules["max_per_hour"] == 120 and rules["start"] == "10:00"
    assert c.get(f"/robot/runs/{run_id}/results.csv").text.startswith("name,number,status")
    assert json.loads(c.get("/api/version").text)["version"] >= 0


def test_openai_voice_names_are_fixed_or_dropped(tmp_path):
    assert robotdial.config_overrides({"voice": "Marin"}, "openai_realtime")["voice"] == "marin"
    assert "voice" not in robotdial.config_overrides({"voice": "Bob"}, "openai_realtime")


def test_refused_session_settings_end_the_call(tmp_path):
    db = make_db(tmp_path)
    hung = []
    session = SimpleNamespace(
        info=SimpleNamespace(request=None, profile=db.profile_by_extension("2"), line="line1"),
        db=db, settings={**db.all_settings(), "openai_api_key": "x"},
        add_transcript=lambda r, t: None,
        hangup=lambda reason, after_playback=True: hung.append(reason))
    session.config = session.info.profile["config"]
    rt = OpenAIRealtimeProvider(session)
    asyncio.run(rt._handle({"type": "error", "error": {
        "type": "invalid_request_error", "code": "invalid_value",
        "message": "Invalid value: 'Marin'.", "param": "session.audio.output.voice"}}))
    assert hung and "Marin" in hung[0]


def test_voice_and_model_lists_follow_profile_and_language(tmp_path, monkeypatch):
    monkeypatch.setenv("AIPHONE_ASTERISK_DIR", str(tmp_path / "ast"))
    from fastapi.testclient import TestClient
    from aiphone.scheduler import Scheduler
    from aiphone.web.app import create_app, hash_password
    db = make_db(tmp_path)
    claude, gpt = db.profile_by_extension("1"), db.profile_by_extension("2")
    nl = asyncio.run(robotdial.voice_options(claude, "nl", {}))
    values = [v for v, _ in nl["options"]]
    assert values[0] == "" and "aura-2-beatrix-nl" in values and "aura-2-thalia-en" not in values
    assert "Automatic" in nl["options"][0][1]  # profile voice is English
    rt = [v for v, _ in asyncio.run(robotdial.voice_options(gpt, "nl", {}))["options"]]
    assert "marin" in rt and "Marin" not in rt
    # No voice chosen: a Dutch Deepgram voice is used for a Dutch mission.
    over = robotdial.config_overrides({"language": "nl"}, "claude_pipeline", claude)
    assert over["tts_voice"] == "aura-2-beatrix-nl"
    assert "tts_voice" not in robotdial.config_overrides({"language": "en"}, "claude_pipeline",
                                                         claude)

    db.set("admin_password_hash", hash_password("password1"))
    m = CallManager(db)
    c = TestClient(create_app(db, m, Scheduler(db, m)))
    c.post("/login", data={"password": "password1"})
    j = c.get(f"/robot/voices?profile_id={gpt['id']}&language=nl").json()
    assert {"value": "cedar", "label": "Cedar"} in j["options"]
    assert any(o["value"] == "gpt-realtime-mini" for o in j["models"])
    base = {"name": "M", "goal": "g", "on_behalf_of": "R", "language": "nl",
            "profile_id": str(gpt["id"]), "max_minutes": "5"}
    c.post("/robot/missions/new", data={**base, "voice": "Marin", "model": "claude-opus-5-5"})
    cfg = robotdial.missions(db)[0]["config"]
    assert cfg["voice"] == "" and cfg["model"] == ""
    c.post(f"/robot/missions/{robotdial.missions(db)[0]['id']}",
           data={**base, "voice": "cedar", "model": "gpt-realtime-mini"})
    cfg = robotdial.missions(db)[0]["config"]
    assert (cfg["voice"], cfg["model"]) == ("cedar", "gpt-realtime-mini")
    page = c.get(f"/robot/missions/{robotdial.missions(db)[0]['id']}").text
    assert '<option value="cedar" selected>' in page and "voicePicker()" in page


def test_call_page_shows_the_mission_not_the_internal_opening(tmp_path, monkeypatch):
    monkeypatch.setenv("AIPHONE_ASTERISK_DIR", str(tmp_path / "ast"))
    from fastapi.testclient import TestClient
    from aiphone.scheduler import Scheduler
    from aiphone.web.app import create_app, hash_password
    db = make_db(tmp_path)
    mid = make_mission(db, goal="Vraag of ze naar het feest komen.")
    robotdial.create_run(db, mid, [robotdial.save_contact(db, None, "Jan", "0612345678")])
    dialer, manager, ami = make_dialer(db)
    uid = asyncio.run(dialer.tick(time.time()))
    db.set("admin_password_hash", hash_password("password1"))
    c = TestClient(create_app(db, manager, Scheduler(db, manager)))
    c.post("/login", data={"password": "password1"})
    page = c.get(f"/calls/{uid}").text
    assert "Appointments</a>: Vraag of ze naar het feest komen." in page
    assert "Introduce yourself" not in page


def test_recording_option_and_call_page(tmp_path, monkeypatch):
    monkeypatch.setenv("AIPHONE_ASTERISK_DIR", str(tmp_path / "ast"))
    from fastapi.testclient import TestClient
    from aiphone.recording import Recorder, recordings_dir
    from aiphone.scheduler import Scheduler
    from aiphone.web.app import create_app, hash_password
    db = make_db(tmp_path)
    mid = make_mission(db, record=True)
    robotdial.create_run(db, mid, [robotdial.save_contact(db, None, "Jan", "0612345678")])
    dialer, manager, ami = make_dialer(db)
    uid = asyncio.run(dialer.tick(time.time()))
    assert db.call(uid)["request"]["record"] is True
    rec = Recorder(recordings_dir(db) / f"{uid}.wav")
    rec.add(0, b"\x01\x00" * 8000)
    rec.save()
    db.set("admin_password_hash", hash_password("password1"))
    c = TestClient(create_app(db, manager, Scheduler(db, manager)))
    c.post("/login", data={"password": "password1"})
    page = c.get(f"/calls/{uid}").text
    assert f'src="/calls/{uid}/recording.wav"' in page
    r = c.get(f"/calls/{uid}/recording.wav?download=1")
    assert r.status_code == 200 and r.content[:4] == b"RIFF"
    assert "attachment" in r.headers["content-disposition"]
    assert c.get("/calls/../etc/recording.wav").status_code == 404
    c.post(f"/calls/{uid}/recording/delete")
    assert c.get(f"/calls/{uid}/recording.wav").status_code == 404
    assert "Record the calls" in c.get(f"/robot/missions/{mid}").text
