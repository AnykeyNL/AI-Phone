"""The AI can create, list and cancel scheduled calls during a call."""

import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

from aiphone import phonetools
from aiphone.db import Database
from aiphone.providers import default_profile_config
from aiphone.providers.claude_pipeline import ClaudePipelineProvider
from aiphone.providers.openai_realtime import OpenAIRealtimeProvider


class FakeCall:
    def __init__(self, db, provider="claude_pipeline"):
        self.db = db
        self.config = default_profile_config(provider)
        self.settings = {**db.all_settings(), "openai_api_key": "x"}
        profile = db.profile_by_extension("1")
        self.info = SimpleNamespace(request=None, line="line2", profile=profile)
        self.transcript = []
        self.is_playing = False

    def add_transcript(self, role, text):
        self.transcript.append((role, text))

    def play(self, pcm, tag=None):
        pass

    def clear_playback(self):
        return {}

    def touch(self):
        pass

    def hangup(self, reason, after_playback=True):
        self.transcript.append(("hangup", reason))

    async def wait_playback_done(self):
        pass


def make_db(tmp_path):
    db = Database(tmp_path / "t.db")
    lines = db.get("lines")
    for l in lines:
        l["enabled"] = True
    lines[1]["label"] = "Bedroom"
    db.set("lines", lines)
    return db


def test_schedule_list_and_cancel(tmp_path):
    db = make_db(tmp_path)
    call = FakeCall(db)
    out = phonetools.run(call, "schedule_call", {
        "repeat": "weekly", "time": "7:00", "weekdays": ["mon", "tue", "wed", "thu", "fri"],
        "message": "Good morning, time to get up!"})
    assert out["ok"], out
    s = db.schedules()[0]
    assert (s["kind"], s["at_time"], s["weekdays"]) == ("weekly", "07:00", "0,1,2,3,4")
    assert s["call"]["line"] == "line2"  # this phone
    assert s["call"]["profile_id"] == call.info.profile["id"]
    assert s["call"]["mode"] == "message" and s["call"]["retries"] == 2
    assert s["enabled"] and s["next_run"] and s["name"] == "Wake-up call"
    assert "Mon, Tue, Wed, Thu, Fri at 07:00" in out["scheduled"]["when"]

    # Once, no date: the next time 06:30 comes around; on the other phone.
    out = phonetools.run(call, "schedule_call", {
        "repeat": "once", "time": "06:30", "message": "Wake up", "phone": "phone port 1",
        "name": "Early"})
    s = db.schedule(out["scheduled"]["id"])
    when = datetime.fromisoformat(s["at_datetime"])
    assert datetime.now() < when < datetime.now() + timedelta(days=1)
    assert s["call"]["line"] == "line1"
    assert out["scheduled"]["next_call"].startswith(("today at 06:30", "tomorrow at 06:30"))

    listed = phonetools.run(call, "list_scheduled_calls", {})["scheduled_calls"]
    assert {x["name"] for x in listed} == {"Wake-up call", "Early"}
    assert phonetools.run(call, "cancel_scheduled_call", {"id": s["id"]})["ok"]
    assert [x["name"] for x in db.schedules()] == ["Wake-up call"]
    assert "error" in phonetools.run(call, "cancel_scheduled_call", {"id": 999})


def test_schedule_errors(tmp_path):
    call = FakeCall(make_db(tmp_path))
    assert "error" in phonetools.run(call, "schedule_call", {"repeat": "once", "time": "25:00",
                                                             "message": "x"})
    assert "error" in phonetools.run(call, "schedule_call", {"repeat": "weekly",
                                                             "time": "07:00", "message": "x"})
    assert "error" in phonetools.run(call, "schedule_call", {
        "repeat": "once", "time": "07:00", "date": "2000-01-01", "message": "x"})
    assert "error" in phonetools.run(call, "schedule_call", {"repeat": "daily", "time": "07:00"})
    assert call.db.schedules() == []


def test_switch_off_per_profile(tmp_path):
    call = FakeCall(make_db(tmp_path))
    call.config["allow_schedules"] = False
    p = ClaudePipelineProvider(call)
    assert "schedule_call" not in [t["name"] for t in p._tools()]
    assert "schedule_call" not in p.instructions()
    call.config["allow_schedules"] = True
    assert "schedule_call" in [t["name"] for t in p._tools()]
    assert "schedule_call" in p.instructions()


def test_claude_runs_the_tool_and_continues(tmp_path):
    db = make_db(tmp_path)
    call = FakeCall(db)
    use = SimpleNamespace(type="tool_use", id="tu1", name="schedule_call",
                          input={"repeat": "daily", "time": "07:15", "message": "Rise and shine"})
    use.to_dict = lambda: {"type": "tool_use", "id": "tu1", "name": "schedule_call",
                           "input": use.input}
    rounds = [
        ([SimpleNamespace(type="text", text="Sure.")],
         SimpleNamespace(stop_reason="tool_use",
                         content=[{"type": "text", "text": "Sure."}, use])),
        ([SimpleNamespace(type="text", text="I'll call you every day at a quarter past seven.")],
         SimpleNamespace(stop_reason="end_turn", content=[])),
    ]
    calls = []

    class FakeStream:
        def __init__(self, kw):
            calls.append({**kw, "messages": json.loads(json.dumps(kw["messages"]))})
            self.events, self.final = rounds[len(calls) - 1]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def __aiter__(self):
            for e in self.events:
                yield e

        async def get_final_message(self):
            return self.final

    spoken = []

    class FakeTTS:
        async def stream(self, text):
            spoken.append(text)
            yield b"\x00\x00"

    p = ClaudePipelineProvider(call)
    p.client = SimpleNamespace(messages=SimpleNamespace(stream=lambda **kw: FakeStream(kw)))
    p.tts = FakeTTS()
    p.history = [{"role": "user", "content": "Wake me up every day at 7:15"}]
    asyncio.run(p._respond())

    assert len(calls) == 2
    sent = calls[1]["messages"]
    assert sent[-2] == {"role": "assistant", "content": [
        {"type": "text", "text": "Sure."},
        {"type": "tool_use", "id": "tu1", "name": "schedule_call", "input": use.input}]}
    result = sent[-1]["content"][0]
    assert sent[-1]["role"] == "user" and result["tool_use_id"] == "tu1"
    assert json.loads(result["content"])["ok"] is True
    s = db.schedules()[0]
    assert (s["kind"], s["at_time"], s["call"]["text"]) == ("daily", "07:15", "Rise and shine")
    assert spoken == ["Sure.", "I'll call you every day at a quarter past seven."]
    assert p.history[-1] == {"role": "assistant",
                             "content": "I'll call you every day at a quarter past seven."}
    assert ("assistant", "Sure. I'll call you every day at a quarter past seven."
            ) in call.transcript
    assert any(r == "system" and t.startswith("Scheduled: Wake-up call") for r, t in call.transcript)
    roles = [m["role"] for m in p.history]
    assert roles == ["user", "assistant", "user", "assistant"]


def test_openai_runs_the_tool(tmp_path):
    db = make_db(tmp_path)
    call = FakeCall(db, "openai_realtime")
    p = OpenAIRealtimeProvider(call)
    names = [t["name"] for t in p._session_config("gpt-realtime")["tools"]]
    assert "schedule_call" in names
    sent = []

    async def fake_send(ev):
        sent.append(ev)

    p._send = fake_send

    async def run():
        await p._handle({"type": "response.created"})
        await p._handle({"type": "response.function_call_arguments.done",
                         "name": "schedule_call", "call_id": "c9", "arguments": json.dumps(
                             {"repeat": "once", "time": "08:00", "message": "Meeting at nine"})})
        await asyncio.sleep(0.05)
        assert sent[0]["item"]["call_id"] == "c9"
        assert json.loads(sent[0]["item"]["output"])["ok"] is True
        await p._handle({"type": "response.done", "response": {"status": "completed"}})
        await asyncio.sleep(0.05)
        assert sent[-1] == {"type": "response.create"}

    asyncio.run(run())
    assert db.schedules()[0]["call"]["text"] == "Meeting at nine"
