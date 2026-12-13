"""Robot Dial: the AI calls people from a phonebook to achieve a mission.

* A **mission** is the goal of the calls plus the dial settings: which AI
  profile (and optionally another model, language or voice), the name the AI
  uses, on whose behalf it calls and its style.
* The **phonebook** holds the people that may be called.
* A **run** calls the chosen contacts one by one through the SIP account. The
  AI reports the outcome of each call with the ``report_outcome`` tool, which
  ends up in the run's results.

Safeguards are built in and cannot be switched off: the AI always says up
front, in one casual phrase, that it is the digital assistant of whoever it calls
for and never claims to be human; the person can
say "don't call me again" (the contact is then marked *do not call* and never
called again), calls only go out inside the calling hours, one at a time,
with a pause in between and a limit per hour, and only to phonebook numbers.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import re
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any

from . import asterisk

if TYPE_CHECKING:
    from .call import CallSession

log = logging.getLogger("aiphone.robotdial")

LANGUAGES = {
    "nl": "Dutch", "en": "English", "de": "German", "fr": "French", "es": "Spanish",
    "it": "Italian",
}

STYLES = [
    "Friendly, warm and to the point",
    "Professional and businesslike",
    "Relaxed and informal",
    "Patient and clear, speaking slowly",
]

OUTCOMES = {
    "success": "Mission achieved",
    "partial": "Partly achieved",
    "callback": "Call back later",
    "not_interested": "Not interested",
    "wrong_person": "Wrong person / number",
    "voicemail": "Voicemail",
    "opted_out": "Do not call again",
    "unclear": "No outcome reported",
}

TARGET_STATUSES = {
    "pending": "waiting",
    "calling": "calling",
    "done": "done",
    "no-answer": "no answer",
    "failed": "failed",
    "skipped": "skipped (do not call)",
    "cancelled": "cancelled",
}

DEFAULT_MISSION: dict[str, Any] = {
    "goal": "",
    "background": "",
    "success": "",
    "collect": "",
    "caller_name": "Sam",
    "on_behalf_of": "",
    "style": STYLES[0],
    "language": "nl",
    "profile_id": None,
    "model": "",
    "voice": "",
    "max_minutes": 5,
    "allow_web_search": False,
    "mention_opt_out": True,
    "introduce_as_assistant": True,
    "record": False,
}

FINAL_CALL_STATUSES = ("completed", "no-answer", "failed")


# -------------------------------------------------------------------- store
def _now() -> float:
    return time.time()


def missions(db) -> list[dict[str, Any]]:
    rows = db.query("SELECT * FROM rd_missions ORDER BY name")
    for r in rows:
        r["config"] = {**DEFAULT_MISSION, **json.loads(r["config"] or "{}")}
    return rows


def mission(db, mission_id: int) -> dict[str, Any] | None:
    r = db.query_one("SELECT * FROM rd_missions WHERE id = ?", (mission_id,))
    if r:
        r["config"] = {**DEFAULT_MISSION, **json.loads(r["config"] or "{}")}
    return r


def save_mission(db, mission_id: int | None, name: str, config: dict[str, Any]) -> int:
    data = json.dumps({**DEFAULT_MISSION, **config})
    if mission_id is None:
        cur = db.execute("INSERT INTO rd_missions(name, config, created) VALUES(?, ?, ?)",
                         (name, data, _now()))
        return int(cur.lastrowid)
    db.execute("UPDATE rd_missions SET name = ?, config = ? WHERE id = ?",
               (name, data, mission_id))
    return mission_id


def delete_mission(db, mission_id: int) -> None:
    db.execute("DELETE FROM rd_missions WHERE id = ?", (mission_id,))


def contacts(db) -> list[dict[str, Any]]:
    rows = db.query("SELECT * FROM rd_contacts ORDER BY name COLLATE NOCASE")
    for r in rows:
        r["do_not_call"] = bool(r["do_not_call"])
    return rows


def contact(db, contact_id: int) -> dict[str, Any] | None:
    r = db.query_one("SELECT * FROM rd_contacts WHERE id = ?", (contact_id,))
    if r:
        r["do_not_call"] = bool(r["do_not_call"])
    return r


def save_contact(db, contact_id: int | None, name: str, number: str, company: str = "",
                 notes: str = "", do_not_call: bool = False) -> int:
    number = asterisk.clean_number(number)
    if len(number) < 3:
        raise ValueError("Enter a phone number, e.g. 0612345678")
    name = (name or "").strip() or number
    vals = (name[:100], number, (company or "").strip()[:100], (notes or "").strip()[:2000],
            int(bool(do_not_call)))
    if contact_id is None:
        cur = db.execute(
            "INSERT INTO rd_contacts(name, number, company, notes, do_not_call, created) "
            "VALUES(?, ?, ?, ?, ?, ?)", (*vals, _now()))
        return int(cur.lastrowid)
    db.execute("UPDATE rd_contacts SET name=?, number=?, company=?, notes=?, do_not_call=? "
               "WHERE id=?", (*vals, contact_id))
    return contact_id


def delete_contact(db, contact_id: int) -> None:
    db.execute("DELETE FROM rd_contacts WHERE id = ?", (contact_id,))


def import_contacts(db, text: str) -> tuple[int, list[str]]:
    """Add contacts from CSV text: name, number[, company[, notes]] per line.
    Numbers already in the phonebook are skipped. Returns (added, problems)."""
    existing = {c["number"] for c in contacts(db)}
    added, problems = 0, []
    first = next((l for l in text.splitlines() if l.strip()), "")
    delimiter = "\t" if "\t" in first else ";" if ";" in first else ","
    for i, row in enumerate(csv.reader(io.StringIO(text.strip()), delimiter=delimiter),
                            start=1):
        row = [c.strip() for c in row]
        if not any(row):
            continue
        if i == 1 and row and row[0].lower() in ("name", "naam"):
            continue  # header
        if len(row) == 1:
            row = ["", row[0]]
        name, number = row[0], row[1]
        if not re.search(r"\d{3}", number) and re.search(r"\d{3}", name):
            name, number = number, name  # number first
        clean = asterisk.clean_number(number)
        if len(clean) < 3:
            problems.append(f"line {i}: no phone number")
            continue
        if clean in existing:
            continue
        save_contact(db, None, name, clean, row[2] if len(row) > 2 else "",
                     row[3] if len(row) > 3 else "")
        existing.add(clean)
        added += 1
    return added, problems


def set_do_not_call(db, contact_id: int | None, number: str = "") -> None:
    if contact_id:
        db.execute("UPDATE rd_contacts SET do_not_call = 1 WHERE id = ?", (contact_id,))
    if number:
        db.execute("UPDATE rd_contacts SET do_not_call = 1 WHERE number = ?",
                   (asterisk.clean_number(number),))
    # Stop any other run from calling this person.
    db.execute("UPDATE rd_targets SET status = 'skipped', updated = ? "
               "WHERE status = 'pending' AND (contact_id = ? OR number = ?)",
               (_now(), contact_id or -1, asterisk.clean_number(number or "") or "-"))


def runs(db) -> list[dict[str, Any]]:
    rows = db.query("SELECT * FROM rd_runs ORDER BY id DESC")
    counts = db.query("SELECT run_id, status, outcome, COUNT(*) AS n FROM rd_targets "
                      "GROUP BY run_id, status, outcome")
    for r in rows:
        r["mission"] = json.loads(r["mission"] or "{}")
        r["counts"] = _counts([c for c in counts if c["run_id"] == r["id"]])
    return rows


def run(db, run_id: int) -> dict[str, Any] | None:
    r = db.query_one("SELECT * FROM rd_runs WHERE id = ?", (run_id,))
    if r:
        r["mission"] = json.loads(r["mission"] or "{}")
        r["counts"] = _counts(db.query(
            "SELECT status, outcome, COUNT(*) AS n FROM rd_targets WHERE run_id = ? "
            "GROUP BY status, outcome", (run_id,)))
    return r


def _counts(rows: list[dict[str, Any]]) -> dict[str, int]:
    out = {"total": 0, "open": 0, "success": 0}
    for c in rows:
        out["total"] += c["n"]
        out[c["status"]] = out.get(c["status"], 0) + c["n"]
        if c["status"] in ("pending", "calling"):
            out["open"] += c["n"]
        if c["outcome"] == "success":
            out["success"] += c["n"]
    return out


def targets(db, run_id: int) -> list[dict[str, Any]]:
    rows = db.query("SELECT * FROM rd_targets WHERE run_id = ? ORDER BY id", (run_id,))
    for r in rows:
        r["calls"] = json.loads(r["calls"] or "[]")
        r["details"] = json.loads(r["details"] or "{}")
    return rows


def target(db, target_id: int) -> dict[str, Any] | None:
    r = db.query_one("SELECT * FROM rd_targets WHERE id = ?", (target_id,))
    if r:
        r["calls"] = json.loads(r["calls"] or "[]")
        r["details"] = json.loads(r["details"] or "{}")
    return r


def update_target(db, target_id: int, **fields: Any) -> None:
    for key in ("calls", "details"):
        if key in fields and not isinstance(fields[key], str):
            fields[key] = json.dumps(fields[key])
    fields["updated"] = _now()
    sets = ", ".join(f"{k} = ?" for k in fields)
    db.execute(f"UPDATE rd_targets SET {sets} WHERE id = ?", [*fields.values(), target_id])


def create_run(db, mission_id: int, contact_ids: list[int], name: str = "") -> int:
    m = mission(db, mission_id)
    if not m:
        raise ValueError("Choose a mission")
    if not (m["config"].get("goal") or "").strip():
        raise ValueError("The mission has no goal yet")
    if not (m["config"].get("on_behalf_of") or "").strip():
        raise ValueError("Fill in on whose behalf the AI calls (mission settings)")
    chosen = [c for c in contacts(db) if c["id"] in set(contact_ids)]
    if not chosen:
        raise ValueError("Choose at least one person to call")
    snapshot = {"id": m["id"], "name": m["name"], **m["config"]}
    name = (name or "").strip() or f"{m['name']} {datetime.now().strftime('%Y-%m-%d %H:%M')}"
    cur = db.execute("INSERT INTO rd_runs(mission_id, name, status, mission, created) "
                     "VALUES(?, ?, 'running', ?, ?)",
                     (m["id"], name[:100], json.dumps(snapshot), _now()))
    run_id = int(cur.lastrowid)
    for c in chosen:
        db.execute("INSERT INTO rd_targets(run_id, contact_id, name, number, status, updated) "
                   "VALUES(?, ?, ?, ?, ?, ?)",
                   (run_id, c["id"], c["name"], c["number"],
                    "skipped" if c["do_not_call"] else "pending", _now()))
    return run_id


def set_run_status(db, run_id: int, status: str) -> None:
    finished = _now() if status in ("finished", "cancelled") else None
    db.execute("UPDATE rd_runs SET status = ?, finished = ? WHERE id = ?",
               (status, finished, run_id))
    if status == "cancelled":
        db.execute("UPDATE rd_targets SET status = 'cancelled', updated = ? "
                   "WHERE run_id = ? AND status = 'pending'", (_now(), run_id))


def results_csv(db, run_id: int) -> str:
    out = io.StringIO()
    w = csv.writer(out)
    rows = targets(db, run_id)
    keys = sorted({k for t in rows for k in t["details"]})
    w.writerow(["name", "number", "status", "attempts", "outcome", "summary", *keys])
    for t in rows:
        w.writerow([t["name"], t["number"], t["status"], t["attempts"],
                    OUTCOMES.get(t["outcome"] or "", t["outcome"] or ""), t["summary"] or "",
                    *[t["details"].get(k, "") for k in keys]])
    return out.getvalue()


# ----------------------------------------------------------- calling hours
def _hhmm(value: str, default: str) -> tuple[int, int]:
    try:
        h, m = (int(x) for x in str(value or default).split(":")[:2])
        return h, m
    except ValueError:
        h, m = default.split(":")
        return int(h), int(m)


def in_calling_hours(rules: dict[str, Any], when: datetime | None = None) -> bool:
    when = when or datetime.now()
    days = {int(d) for d in str(rules.get("days") or "").split(",") if d.strip().isdigit()}
    if when.weekday() not in days:
        return False
    start = _hhmm(rules.get("start"), "09:00")
    end = _hhmm(rules.get("end"), "20:00")
    return start <= (when.hour, when.minute) < end


def describe_hours(rules: dict[str, Any]) -> str:
    names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    days = [names[int(d)] for d in str(rules.get("days") or "").split(",")
            if d.strip().isdigit() and int(d) < 7]
    return f"{', '.join(days) or 'never'}, {rules.get('start')}–{rules.get('end')}"


# ------------------------------------------------------------------ prompt
def language_name(code: str) -> str:
    return LANGUAGES.get((code or "").split("-")[0], code or "the person's language")


def build_instructions(m: dict[str, Any], c: dict[str, Any]) -> str:
    """System prompt for one mission call. The rules at the end are fixed."""
    who = c.get("name") or "the person"
    if c.get("company"):
        who += f" ({c['company']})"
    lang = language_name(m.get("language") or "nl")
    parts = [
        f"You are {m.get('caller_name') or 'an assistant'}, a digital (AI) assistant making a phone "
        f"call on behalf of {m.get('on_behalf_of')}. You are calling {who}.",
        f"Your mission: {m.get('goal')}",
    ]
    if (m.get("background") or "").strip():
        parts.append(f"Background you may use and share: {m['background'].strip()}")
    if (m.get("success") or "").strip():
        parts.append(f"The mission is achieved when: {m['success'].strip()}")
    if (m.get("collect") or "").strip():
        parts.append(f"Information to collect: {m['collect'].strip()}")
    if (c.get("notes") or "").strip():
        parts.append(f"Notes about {c.get('name') or 'this person'}: {c['notes'].strip()}")
    parts.append(f"Style: {m.get('style') or STYLES[0]}.")
    parts.append(f"Speak {lang}. If the person clearly prefers another language, switch to it.")
    name = m.get("caller_name") or "Sam"
    if m.get("introduce_as_assistant", True):
        opening = (
            "Open the call naturally, like a person would: greet them (by first name if you "
            "know it) and introduce yourself with your name as the digital assistant of "
            f"{m.get('on_behalf_of')}, in one short, casual phrase, for example in Dutch "
            f"\"Hoi Jan, met {name}, de digitale assistent van {m.get('on_behalf_of')}\". "
            "Don't dwell on it or repeat it; go straight on to the reason for the call.")
    else:
        opening = (
            "Open the call naturally, like a person would: greet them (by first name if you "
            f"know it) and introduce yourself with your name and {m.get('on_behalf_of')}, "
            f"for example in Dutch \"Hoi Jan, met {name} van {m.get('on_behalf_of')}\". Don't "
            "bring up that you are a digital assistant yourself; go straight on to the reason "
            "for the call.")
    rules = [
        opening,
        "Never claim or suggest that you are a human. If someone asks whether you are a "
        "person or a computer, answer honestly and briefly that you are a digital "
        "assistant, then carry on with the conversation.",
        "If the person does not want to talk, is not interested or asks not to be called "
        "again, do not push: apologise for the disturbance, use the opt_out tool if they "
        "do not want to be called again, say goodbye and use end_call.",
        "Do not pressure people, make no promises or agreements beyond the background "
        "above, and never ask for passwords, PINs, bank or card details.",
        "If you reach the wrong person, apologise, check whether the right person can be "
        "reached at another time, and end the call politely.",
        "If you reach voicemail or an answering machine, leave at most one short sentence "
        "with who you are and why you called, then report the outcome 'voicemail' and "
        "end the call.",
        "Before the call ends, use report_outcome exactly once with the outcome, a "
        "one-sentence summary and the collected information. Then say a short goodbye "
        "and use end_call.",
        "Keep every turn short, one or two sentences, like a real phone call. Never use "
        "lists, markdown or emoji: everything you write is spoken aloud.",
    ]
    if m.get("mention_opt_out", True):
        rules.insert(1, "In your opening, also mention briefly that they can say at any "
                        "time that they do not want to be called again.")
    parts.append("Rules you must always follow:\n- " + "\n- ".join(rules))
    return "\n\n".join(parts)


def opening_text(m: dict[str, Any], c: dict[str, Any]) -> str:
    who = (f"{m.get('caller_name') or 'the assistant'}, the digital assistant of "
           f"{m.get('on_behalf_of')}" if m.get("introduce_as_assistant", True)
           else f"{m.get('caller_name') or 'Sam'} from {m.get('on_behalf_of')}")
    return (f"Speak {language_name(m.get('language'))}. Greet {c.get('name') or 'them'} "
            f"casually and introduce yourself as {who}, in one short phrase, then go on "
            "with the reason for the call as described in your instructions.")


def config_overrides(m: dict[str, Any], provider: str,
                     profile: dict[str, Any] | None = None) -> dict[str, Any]:
    """Profile settings that the mission changes for its calls."""
    over: dict[str, Any] = {
        "greeting": "",
        "allow_end_call": True,
        "allow_schedules": False,  # the person called must not plan calls on your phone
        "allow_web_search": bool(m.get("allow_web_search")),
    }
    model = (m.get("model") or "").strip()
    voice = (m.get("voice") or "").strip()
    if model:
        over["model"] = model
    if provider == "claude_pipeline":
        if m.get("language"):
            over["language"] = m["language"]
        if voice:
            over["tts_voice"] = voice
        elif profile and voice_kind(profile) == "deepgram":
            # A Deepgram voice only speaks its own language: pick one that fits.
            fit = deepgram_default(m.get("language") or "en", profile_voice(profile))
            if fit and fit != profile_voice(profile):
                over["tts_voice"] = fit
    elif provider == "openai_realtime" and voice:
        # OpenAI only accepts its voice names in lower case ("marin", not "Marin");
        # an unknown voice would make the whole call fail, so it is left out.
        from .providers import PROVIDERS
        options = next(f["options"] for f in PROVIDERS["openai_realtime"]["fields"]
                       if f["key"] == "voice")
        if voice.lower() in options:
            over["voice"] = voice.lower()
    return over


# ------------------------------------------------------------------ voices
# Deepgram Aura-2 voices per language (developers.deepgram.com/docs/tts-models).
_DG = {
    "nl": "beatrix:F daphne:F cornelia:F sander:M hestia:F lars:M roman:M rhea:F leda:F",
    "de": "elara:F aurelia:F lara:F julius:M fabian:M kara:F viktoria:F",
    "fr": "agathe:F hector:M",
    "es": ("sirio:M nestor:M carina:F celeste:F alvaro:M diana:F aquila:M selena:F "
           "estrella:F javier:M agustina:F antonia:F gloria:F luciano:M olivia:F silvia:F "
           "valerio:M"),
    "it": "melia:F elio:M flavio:M maia:F cinzia:F cesare:M livia:F dionisio:M demetra:F",
    "en": ("amalthea:F andromeda:F apollo:M arcas:M aries:M asteria:F athena:F atlas:M "
           "aurora:F callista:F cora:F cordelia:F delia:F draco:M electra:F harmonia:F "
           "helena:F hera:F hermes:M hyperion:M iris:F janus:F juno:F jupiter:M luna:F "
           "mars:M minerva:F neptune:M odysseus:M ophelia:F orion:M orpheus:M pandora:F "
           "phoebe:F pluto:M saturn:M selene:F thalia:F theia:F vesta:F zeus:M"),
}
DEEPGRAM_VOICES = {
    lang: [(f"aura-2-{n}-{lang}", f"{n.capitalize()} ({'female' if g == 'F' else 'male'})")
           for n, g in (x.split(":") for x in names.split())]
    for lang, names in _DG.items()
}
OPENAI_TTS_VOICES = ["marin", "cedar", "alloy", "ash", "ballad", "coral", "echo", "fable",
                     "nova", "onyx", "sage", "shimmer", "verse"]
_elevenlabs_cache: dict[str, tuple[float, list[tuple[str, str]]]] = {}


def _lang(code: str) -> str:
    return (code or "en").split("-")[0].lower()


def voice_kind(profile: dict[str, Any] | None) -> str:
    """Which voice list applies: realtime, deepgram, elevenlabs, openai_tts or ''."""
    if not profile:
        return ""
    if profile["provider"] == "openai_realtime":
        return "realtime"
    if profile["provider"] == "claude_pipeline":
        return {"deepgram": "deepgram", "elevenlabs": "elevenlabs",
                "openai": "openai_tts"}.get(profile["config"].get("tts_provider") or "deepgram",
                                            "deepgram")
    return ""


def profile_voice(profile: dict[str, Any] | None) -> str:
    if not profile:
        return ""
    if profile["provider"] == "openai_realtime":
        return profile["config"].get("voice") or "marin"
    return profile["config"].get("tts_voice") or ""


def deepgram_default(language: str, current: str = "") -> str:
    """A Deepgram voice for the language: ``current`` if it fits, else the first."""
    voices = DEEPGRAM_VOICES.get(_lang(language))
    if not voices:
        return current
    if current.endswith(f"-{_lang(language)}"):
        return current
    return voices[0][0]


async def elevenlabs_voices(api_key: str) -> list[tuple[str, str]]:
    """The voices in the ElevenLabs account (cached for 10 minutes)."""
    if not api_key:
        return []
    hit = _elevenlabs_cache.get(api_key)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    import httpx
    async with httpx.AsyncClient(timeout=8) as client:
        r = await client.get("https://api.elevenlabs.io/v1/voices",
                             headers={"xi-api-key": api_key})
        r.raise_for_status()
        data = r.json()
    voices = sorted(((v["voice_id"], v.get("name") or v["voice_id"])
                     for v in data.get("voices", []) if v.get("voice_id")),
                    key=lambda v: v[1].lower())
    _elevenlabs_cache[api_key] = (time.time(), voices)
    return voices


async def voice_options(profile: dict[str, Any] | None, language: str,
                        settings: dict[str, Any]) -> dict[str, Any]:
    """The voices a mission can choose for this profile and language.

    Returns {"options": [(value, label)], "note": str}. The first option, value
    "", means the profile's own voice (or, for a Deepgram voice in another
    language, the first voice in the mission's language)."""
    from .providers import PROVIDERS
    kind = voice_kind(profile)
    own = profile_voice(profile)
    note = ""
    if kind == "realtime":
        voices = next(f["options"] for f in PROVIDERS["openai_realtime"]["fields"]
                      if f["key"] == "voice")
        opts = [(v, v.capitalize()) for v in voices]
        note = "ChatGPT voices speak every language."
    elif kind == "deepgram":
        lang = _lang(language)
        opts = list(DEEPGRAM_VOICES.get(lang, []))
        if not opts:
            opts = [(v, f"{label}, English") for v, label in DEEPGRAM_VOICES["en"]]
            note = f"Deepgram has no {language_name(lang)} voices; choose ElevenLabs or OpenAI " \
                   "speech in the AI profile for this language."
        if own and not own.endswith(f"-{lang}") and opts:
            own_label = f"{deepgram_default(lang, own)} ({language_name(lang)})"
            return {"options": [("", f"Automatic: {own_label}")] + opts,
                    "note": note or f"The profile's voice {own} doesn't speak "
                                    f"{language_name(lang)}, so a {language_name(lang)} voice "
                                    "is used."}
    elif kind == "openai_tts":
        opts = [(v, v.capitalize()) for v in OPENAI_TTS_VOICES]
        note = "OpenAI voices speak every language."
    elif kind == "elevenlabs":
        try:
            opts = await elevenlabs_voices(settings.get("elevenlabs_api_key") or "")
            note = "Voices from your ElevenLabs account; multilingual voices speak every language."
        except Exception as exc:  # noqa: BLE001
            opts = []
            note = f"Could not load your ElevenLabs voices ({exc})."
        if not opts:
            note = note or "Add your ElevenLabs API key on the Settings page to choose a voice."
    else:
        opts = []
    label = dict(opts).get(own, own)
    return {"options": [("", f"Profile's voice ({label})" if own else "Profile's voice")] + opts,
            "note": note}


# ------------------------------------------------------------- call tools
TOOL_NAMES = {"report_outcome", "opt_out"}


def tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": "report_outcome",
            "description": (
                "Record the result of this call for the person who gave you the mission. "
                "Use it once, near the end of the call, before saying goodbye."),
            "parameters": {
                "type": "object",
                "required": ["outcome", "summary"],
                "properties": {
                    "outcome": {"type": "string", "enum": [k for k in OUTCOMES if k != "unclear"],
                                "description": (
                                    "success: mission achieved; partial: partly; callback: "
                                    "they asked to be called back later; not_interested; "
                                    "wrong_person; voicemail; opted_out: they do not want "
                                    "to be called again")},
                    "summary": {"type": "string",
                                "description": "One or two sentences: what was agreed or said"},
                    "collected": {"type": "object", "additionalProperties": {"type": "string"},
                                  "description": "The information collected, as short "
                                                 "key-value pairs"},
                    "callback_time": {"type": "string",
                                      "description": "For callback: when to call back, as said"},
                },
            },
        },
        {
            "name": "opt_out",
            "description": (
                "The person does not want to be called again. Their number is put on the "
                "do-not-call list right away. Then apologise, say goodbye and end the call."),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    ]


def run_tool(call: "CallSession", name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Run a mission tool for a Robot Dial call. Never raises."""
    try:
        robot = (call.info.request or {}).get("robot") or {}
        target_id = robot.get("target_id")
        db = call.db
        t = target(db, int(target_id)) if target_id else None
        if name == "opt_out":
            set_do_not_call(db, robot.get("contact_id"), robot.get("number", ""))
            if t:
                update_target(db, t["id"], outcome="opted_out",
                              summary=t.get("summary") or "Asked not to be called again.")
            call.add_transcript("system", "Number put on the do-not-call list")
            return {"ok": True, "note": "They will not be called again. Say goodbye now."}
        if name == "report_outcome":
            outcome = str(args.get("outcome") or "")
            if outcome not in OUTCOMES:
                outcome = "unclear"
            summary = str(args.get("summary") or "").strip()[:1000]
            collected = args.get("collected") or {}
            if not isinstance(collected, dict):
                collected = {"info": str(collected)}
            collected = {str(k)[:60]: str(v)[:500] for k, v in list(collected.items())[:30]}
            if args.get("callback_time"):
                collected["callback_time"] = str(args["callback_time"])[:200]
            if t:
                if t.get("outcome") == "opted_out":
                    outcome = "opted_out"
                update_target(db, t["id"], outcome=outcome, summary=summary,
                              details={**t["details"], **collected})
            if outcome == "opted_out":
                set_do_not_call(db, robot.get("contact_id"), robot.get("number", ""))
            call.add_transcript("system", f"Outcome: {OUTCOMES[outcome]}. {summary}")
            return {"ok": True}
        return {"error": f"Unknown tool {name}"}
    except Exception as exc:  # noqa: BLE001
        log.exception("Tool %s failed", name)
        return {"error": str(exc)}


# ------------------------------------------------------------------ dialer
class RobotDialer:
    """Calls the contacts of running runs one at a time, within the rules."""

    TICK = 5
    STUCK_AFTER = 3600  # a 'calling' target without a finished call after this is failed

    def __init__(self, db, manager):
        self.db = db
        self.manager = manager
        self._task: asyncio.Task | None = None
        self.last_started = 0.0
        self.status = ""  # why nothing is being called right now, for the web page

    def start(self) -> None:
        # A restart interrupts calls: whatever was 'calling' is re-checked by tick().
        self._task = asyncio.create_task(self._loop())

    def rules(self) -> dict[str, Any]:
        from .db import DEFAULT_SETTINGS
        return {**DEFAULT_SETTINGS["robot_dial"], **(self.db.get("robot_dial") or {})}

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.TICK)
            try:
                await self.tick()
            except Exception:  # noqa: BLE001
                log.exception("Robot Dial tick failed")

    def stop_all(self) -> None:
        for r in runs(self.db):
            if r["status"] == "running":
                set_run_status(self.db, r["id"], "paused")
        for uid, s in list(self.manager.sessions.items()):
            if (s.info.request or {}).get("robot"):
                s.hangup("Robot Dial stopped", after_playback=False)
        self.manager.notify()

    # ------------------------------------------------------------- one step
    async def tick(self, now: float | None = None) -> str | None:
        """Check calls in progress and start the next one if allowed.
        Returns the call id of a call that was started."""
        now = now or time.time()
        busy = self._check_active(now)
        self._finish_runs()
        running = [r for r in runs(self.db) if r["status"] == "running"]
        if not running:
            self.status = ""
            return None
        if busy:
            self.status = "A call is in progress."
            return None
        rules = self.rules()
        if not in_calling_hours(rules, datetime.fromtimestamp(now)):
            self.status = f"Outside calling hours ({describe_hours(rules)})."
            return None
        if not asterisk.trunk_active(self.db.all_settings()):
            self.status = "The SIP account is not set up (Speed dial page)."
            return None
        pause = max(5, int(rules.get("pause_seconds") or 20))
        if now - self.last_started < pause:
            self.status = "Pausing between calls."
            return None
        per_hour = max(1, int(rules.get("max_per_hour") or 20))
        recent = self.db.query_one(
            "SELECT COUNT(*) AS n FROM calls WHERE direction = 'robot-dial' AND started > ?",
            (now - 3600,))["n"]
        if recent >= per_hour:
            self.status = f"Limit of {per_hour} calls per hour reached; waiting."
            return None
        ids = [r["id"] for r in running]
        t = self.db.query_one(
            f"SELECT * FROM rd_targets WHERE status = 'pending' AND run_id IN "
            f"({','.join('?' * len(ids))}) AND (next_try IS NULL OR next_try <= ?) "
            "ORDER BY run_id, attempts, id LIMIT 1", [*ids, now])
        if not t:
            self.status = "Waiting to retry people who did not answer."
            return None
        return await self._call(t, next(r for r in running if r["id"] == t["run_id"]),
                                rules, now)

    def _check_active(self, now: float) -> bool:
        busy = False
        for t in self.db.query("SELECT * FROM rd_targets WHERE status = 'calling'"):
            c = self.db.call(t["call_uuid"]) if t["call_uuid"] else None
            if c and c["status"] not in FINAL_CALL_STATUSES:
                if now - c["started"] < self.STUCK_AFTER:
                    busy = True
                    continue
                c = {**c, "status": "failed", "reason": "call never finished"}
            self._finish_target(t, c, now)
        return busy

    def _finish_target(self, t: dict[str, Any], c: dict[str, Any] | None, now: float) -> None:
        rules = self.rules()
        status = c["status"] if c else "failed"
        current = target(self.db, t["id"]) or t
        if status == "completed" and c.get("answered"):
            fields: dict[str, Any] = {"status": "done", "next_try": None}
            if not current.get("outcome"):
                fields["outcome"] = "unclear"
                fields["summary"] = c.get("reason") or "The call ended without an outcome."
            update_target(self.db, t["id"], **fields)
        else:
            reason = (c or {}).get("reason") or "could not call"
            max_attempts = max(1, int(rules.get("max_attempts") or 3))
            if current["attempts"] < max_attempts and status != "completed":
                wait = max(1, int(rules.get("retry_minutes") or 60)) * 60
                update_target(self.db, t["id"], status="pending", next_try=now + wait,
                              summary=f"Try {current['attempts']}: {reason}")
            else:
                update_target(self.db, t["id"],
                              status="no-answer" if status == "no-answer" else "failed",
                              next_try=None, summary=f"Try {current['attempts']}: {reason}")
        self.manager.notify()

    def _finish_runs(self) -> None:
        for r in runs(self.db):
            if r["status"] in ("running", "paused") and r["counts"]["open"] == 0:
                set_run_status(self.db, r["id"], "finished")
                log.info("Robot Dial run %s finished", r["name"])
                self.manager.notify()

    async def _call(self, t: dict[str, Any], r: dict[str, Any], rules: dict[str, Any],
                    now: float) -> str | None:
        m = r["mission"]
        c = contact(self.db, t["contact_id"]) if t["contact_id"] else None
        if c and c["do_not_call"]:
            update_target(self.db, t["id"], status="skipped")
            return None
        c = c or {"name": t["name"], "number": t["number"], "company": "", "notes": ""}
        # Only numbers that are (still) in the phonebook are called.
        if not self.db.query_one("SELECT id FROM rd_contacts WHERE number = ?", (t["number"],)):
            update_target(self.db, t["id"], status="cancelled",
                          summary="Removed from the phonebook")
            return None
        profile = self.db.profile(int(m["profile_id"])) if m.get("profile_id") else None
        provider = profile["provider"] if profile else ""
        request = {
            "number": t["number"],
            "profile_id": m.get("profile_id"),
            "mode": "mission",
            "text": opening_text(m, c),
            "instructions": build_instructions(m, c),
            "config": config_overrides(m, provider, profile),
            "max_seconds": max(60, int(float(m.get("max_minutes") or 5) * 60)),
            "ring_seconds": int(rules.get("ring_seconds") or 30),
            "retries": 0,
            "record": bool(m.get("record")),
            "label": f"{m.get('name')} → {c['name']} ({t['number']})",
            "source": f"Robot Dial: {r['name']}",
            "robot": {"run_id": r["id"], "target_id": t["id"], "contact_id": t["contact_id"],
                      "number": t["number"], "mission": m.get("name"),
                      "run": r["name"], "goal": m.get("goal")},
        }
        self.last_started = now
        attempts = t["attempts"] + 1
        try:
            uid = await self.manager.originate(request)
        except Exception as exc:  # noqa: BLE001
            log.warning("Robot Dial call to %s failed: %s", t["number"], exc)
            update_target(self.db, t["id"], attempts=attempts, status="pending",
                          next_try=now + max(1, int(rules.get("retry_minutes") or 60)) * 60,
                          summary=f"Try {attempts}: {exc}")
            if attempts >= max(1, int(rules.get("max_attempts") or 3)):
                update_target(self.db, t["id"], status="failed", next_try=None)
            self.manager.notify()
            return None
        calls = json.loads(t["calls"] or "[]") + [uid]
        update_target(self.db, t["id"], status="calling", attempts=attempts, call_uuid=uid,
                      calls=calls, next_try=None)
        self.status = f"Calling {c['name']}."
        log.info("Robot Dial: calling %s for %s", c["name"], m.get("name"))
        self.manager.notify()
        return uid
