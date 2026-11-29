"""Tools the AI can use during a call to manage scheduled calls.

The caller can say "wake me up tomorrow at seven" and the AI creates the same
kind of schedule as the *Outbound calls* page. The definitions are plain
JSON schemas; each provider wraps them in its own tool format.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from .scheduler import describe, next_run

if TYPE_CHECKING:
    from .call import CallSession

log = logging.getLogger("aiphone.phonetools")

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
THIS_PHONE = "this phone"
MAX_SCHEDULES = 50

PROMPT = (
    "You can schedule phone calls for the caller, such as wake-up calls and reminders: "
    "this phone (or another one) rings at the chosen time and you read out a message or "
    "start a conversation. Use schedule_call, list_scheduled_calls and "
    "cancel_scheduled_call. Before scheduling, make sure you know the time and whether it "
    "is once or repeats on certain days; ask if that is unclear. Afterwards confirm the "
    "day and time in one short sentence."
)


def enabled(config: dict[str, Any]) -> bool:
    return bool(config.get("allow_schedules", True))


def definitions(settings: dict[str, Any]) -> list[dict[str, Any]]:
    """[{name, description, parameters}] for the tools."""
    phones = [THIS_PHONE] + [l["label"] for l in settings.get("lines") or [] if l.get("enabled")]
    return [
        {
            "name": "schedule_call",
            "description": (
                "Schedule a call to the phone, e.g. a wake-up call or a reminder. Times are "
                "local time. For a wake-up call use mode 'message' with a friendly wake-up "
                "message, unless the caller wants more (e.g. the weather: then mode "
                "'conversation' with what to talk about)."),
            "parameters": {
                "type": "object",
                "required": ["repeat", "time", "message"],
                "properties": {
                    "repeat": {"type": "string", "enum": ["once", "daily", "weekly"],
                               "description": "once, every day, or on chosen weekdays"},
                    "time": {"type": "string", "description": "24-hour local time, HH:MM"},
                    "date": {"type": "string", "description": (
                        "For repeat 'once': YYYY-MM-DD. Leave out for the next time this "
                        "clock time comes around (today or tomorrow).")},
                    "weekdays": {"type": "array", "items": {"type": "string", "enum": DAYS},
                                 "description": "For repeat 'weekly': the days"},
                    "message": {"type": "string", "description": (
                        "What to say when the phone is answered (mode 'message'), or what "
                        "the conversation is about (mode 'conversation')")},
                    "mode": {"type": "string", "enum": ["message", "conversation"]},
                    "name": {"type": "string", "description": "Short name, e.g. 'Wake-up call'"},
                    "phone": {"type": "string", "enum": phones,
                              "description": "Which phone rings; default this phone"},
                    "retries": {"type": "integer", "minimum": 0, "maximum": 5,
                                "description": "Ring again this often if not answered "
                                               "(default 2)"},
                },
            },
        },
        {
            "name": "list_scheduled_calls",
            "description": "List the scheduled calls with their id, name, times and message.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
        {
            "name": "cancel_scheduled_call",
            "description": ("Delete a scheduled call. Get its id from list_scheduled_calls "
                            "first and check with the caller which one they mean."),
            "parameters": {"type": "object", "required": ["id"],
                           "properties": {"id": {"type": "integer"}}},
        },
    ]


NAMES = {"schedule_call", "list_scheduled_calls", "cancel_scheduled_call"}


def _when(ts: float | None) -> str:
    if not ts:
        return "not planned"
    d = datetime.fromtimestamp(ts).astimezone()
    today = datetime.now().astimezone().date()
    day = ("today" if d.date() == today else "tomorrow" if d.date() == today + timedelta(1)
           else d.strftime("%A %d %B %Y"))
    return f"{day} at {d.strftime('%H:%M')}"


def _summary(s: dict[str, Any]) -> dict[str, Any]:
    return {"id": s["id"], "name": s["name"], "when": describe(s),
            "next_call": _when(s.get("next_run")) if s.get("enabled") else "switched off",
            "mode": s["call"].get("mode"), "message": s["call"].get("text")}


def run(call: "CallSession", name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Run a tool; the result goes back to the AI. Never raises."""
    try:
        if name == "schedule_call":
            return _schedule(call, args or {})
        if name == "list_scheduled_calls":
            return {"scheduled_calls": [_summary(s) for s in call.db.schedules()]}
        if name == "cancel_scheduled_call":
            s = call.db.schedule(int((args or {}).get("id")))
            if not s:
                return {"error": "No scheduled call with that id."}
            call.db.delete_schedule(s["id"])
            call.add_transcript("system", f"Deleted schedule: {s['name']} ({describe(s)})")
            return {"ok": True, "deleted": _summary(s)}
        return {"error": f"Unknown tool {name}"}
    except Exception as exc:  # noqa: BLE001
        log.exception("Tool %s failed", name)
        return {"error": str(exc)}


def _schedule(call: "CallSession", a: dict[str, Any]) -> dict[str, Any]:
    db = call.db
    try:
        hh, mm = (int(x) for x in str(a.get("time") or "").strip().split(":")[:2])
        if not (0 <= hh < 24 and 0 <= mm < 60):
            raise ValueError
    except ValueError:
        return {"error": "time must be HH:MM in 24-hour time, e.g. 07:00"}
    at = f"{hh:02d}:{mm:02d}"
    repeat = a.get("repeat") if a.get("repeat") in ("once", "daily", "weekly") else "once"
    message = str(a.get("message") or "").strip()
    if not message:
        return {"error": "message is required"}
    if len(db.schedules()) >= MAX_SCHEDULES:
        return {"error": "There are too many scheduled calls; delete some first."}

    lines = [l for l in db.get("lines") or [] if l.get("enabled")]
    phone = str(a.get("phone") or THIS_PHONE).strip().lower()
    line = next((l["id"] for l in lines if l["label"].lower() == phone), None)
    if line is None:
        line = call.info.line if any(l["id"] == call.info.line for l in lines) else (
            lines[0]["id"] if lines else "line1")

    data: dict[str, Any] = {"kind": repeat, "at_time": at, "at_datetime": None, "weekdays": ""}
    if repeat == "once":
        if a.get("date"):
            try:
                day = datetime.strptime(str(a["date"]).strip(), "%Y-%m-%d").date()
            except ValueError:
                return {"error": "date must be YYYY-MM-DD"}
        else:
            now = datetime.now()
            day = now.date() if (hh, mm) > (now.hour, now.minute) else now.date() + timedelta(1)
        data["at_datetime"] = f"{day.isoformat()}T{at}"
    elif repeat == "weekly":
        days = sorted({DAYS.index(d) for d in a.get("weekdays") or [] if d in DAYS})
        if not days:
            return {"error": "weekdays is required for repeat 'weekly'"}
        data["weekdays"] = ",".join(str(d) for d in days)
    nxt = next_run(data)
    if nxt is None:
        return {"error": "That time is in the past; choose a time in the future."}
    data.update(
        name=(str(a.get("name") or "").strip() or "Wake-up call")[:60],
        enabled=True,
        next_run=nxt,
        call={"line": line, "profile_id": call.info.profile.get("id"),
              "mode": a.get("mode") if a.get("mode") in ("message", "conversation")
              else "message",
              "text": message[:1000], "allow_reply": True,
              "retries": max(0, min(5, int(a.get("retries") if a.get("retries") is not None
                                           else 2))),
              "retry_delay": 300, "created_by": "phone", "created": time.time()},
    )
    sid = db.save_schedule(None, data)
    s = db.schedule(sid)
    call.add_transcript("system", f"Scheduled: {s['name']}, {describe(s)}: {message}")
    log.info("Schedule %s created by phone: %s", sid, describe(s))
    return {"ok": True, "scheduled": _summary(s)}
