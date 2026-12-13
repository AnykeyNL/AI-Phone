"""Robot Dial pages: missions, phonebook, runs and the calling rules."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from .. import asterisk, robotdial
from ..providers import PROVIDERS


def register(app, db, manager, dialer, render) -> None:
    from .app import flash, form_bool

    def ai_profiles() -> list[dict[str, Any]]:
        return [p for p in db.profiles() if p["provider"] != "echo"]

    def model_options(profile: dict[str, Any] | None, current: str = "") -> list:
        """[(value, label)] for the model dropdown: the profile's model first."""
        if not profile:
            return [("", "Profile's model")]
        field = next((f for f in PROVIDERS[profile["provider"]]["fields"]
                      if f["key"] == "model"), {})
        own = profile["config"].get("model") or field.get("default") or ""
        opts = [("", f"Profile's model ({own})")]
        opts += [(m, m) for m in field.get("suggestions") or []]
        if current and current not in {v for v, _ in opts}:
            opts.append((current, f"{current} (not for this profile, choose another)"))
        return opts

    # ------------------------------------------------------------ overview
    @app.get("/robot", response_class=HTMLResponse)
    async def robot_page(request: Request):
        settings = db.all_settings()
        return render(request, "robot.html", runs=robotdial.runs(db),
                      missions=robotdial.missions(db), contacts=robotdial.contacts(db),
                      rules=dialer.rules(), hours=robotdial.describe_hours(dialer.rules()),
                      trunk_ok=asterisk.trunk_active(settings), dialer_status=dialer.status,
                      profiles={p["id"]: p for p in db.profiles()},
                      languages=robotdial.LANGUAGES)

    @app.post("/robot/rules")
    async def robot_rules(request: Request):
        form = await request.form()
        rules = dialer.rules()
        days = [d for d in form.getlist("days") if d.isdigit() and int(d) < 7]
        rules["days"] = ",".join(days)
        for key in ("start", "end"):
            value = (form.get(key) or "").strip()
            if len(value) >= 4 and ":" in value:
                rules[key] = value[:5]
        limits = {"max_per_hour": (1, 120), "pause_seconds": (5, 3600),
                  "max_attempts": (1, 10), "retry_minutes": (5, 1440),
                  "ring_seconds": (10, 90), "keep_recordings_days": (1, 3650)}
        for key, (lo, hi) in limits.items():
            try:
                rules[key] = max(lo, min(hi, int(form.get(key))))
            except (TypeError, ValueError):
                pass
        if rules["start"] >= rules["end"]:
            flash(request, "The calling hours must end after they start.", "error")
            return RedirectResponse("/robot", 303)
        db.set("robot_dial", rules)
        flash(request, "Calling rules saved.")
        return RedirectResponse("/robot", 303)

    @app.post("/robot/stop")
    async def robot_stop_all(request: Request):
        dialer.stop_all()
        flash(request, "Robot Dial stopped: every run is paused and calls in progress were "
                       "hung up.")
        return RedirectResponse("/robot", 303)

    # ------------------------------------------------------------- missions
    @app.get("/robot/missions/{mid}", response_class=HTMLResponse)
    async def mission_edit(request: Request, mid: str):
        if mid == "new":
            profiles = ai_profiles()
            m = {"id": None, "name": "",
                 "config": {**robotdial.DEFAULT_MISSION,
                            "profile_id": profiles[0]["id"] if profiles else None}}
            src = request.query_params.get("copy")
            if src and src.isdigit() and robotdial.mission(db, int(src)):
                orig = robotdial.mission(db, int(src))
                m = {"id": None, "name": f"{orig['name']} (copy)", "config": orig["config"]}
        else:
            m = robotdial.mission(db, int(mid)) if mid.isdigit() else None
            if not m:
                raise HTTPException(404)
        cfg = m["config"]
        profile = db.profile(int(cfg["profile_id"])) if cfg.get("profile_id") else None
        voices = await robotdial.voice_options(profile, cfg.get("language") or "nl",
                                               db.all_settings())
        if cfg.get("voice") and cfg["voice"] not in {v for v, _ in voices["options"]}:
            voices["options"].append((cfg["voice"], f"{cfg['voice']} (doesn't fit, choose another)"))
        return render(request, "robot_mission.html", m=m, c=cfg,
                      profiles=ai_profiles(), languages=robotdial.LANGUAGES,
                      styles=robotdial.STYLES, models=model_options(profile, cfg.get("model")),
                      voices=voices)

    @app.get("/robot/voices")
    async def voices_api(profile_id: int = 0, language: str = "nl"):
        """Voices for the mission form, for the chosen AI profile and language."""
        profile = db.profile(profile_id) if profile_id else None
        out = await robotdial.voice_options(profile, language, db.all_settings())
        return {"options": [{"value": v, "label": label} for v, label in out["options"]],
                "note": out["note"],
                "models": [{"value": v, "label": label} for v, label in model_options(profile)]}

    @app.post("/robot/missions/{mid}")
    async def mission_save(request: Request, mid: str):
        form = await request.form()
        name = (form.get("name") or "").strip()[:100] or "Unnamed mission"
        config: dict[str, Any] = {}
        for key in ("goal", "background", "success", "collect", "caller_name", "on_behalf_of",
                    "style", "language", "model", "voice"):
            config[key] = (form.get(key) or "").strip()[:4000]
        try:
            config["profile_id"] = int(form.get("profile_id"))
        except (TypeError, ValueError):
            config["profile_id"] = None
        try:
            config["max_minutes"] = max(1, min(30, float(form.get("max_minutes"))))
        except (TypeError, ValueError):
            config["max_minutes"] = 5
        profile = db.profile(config["profile_id"]) if config["profile_id"] else None
        if config["voice"]:
            allowed = await robotdial.voice_options(profile, config["language"],
                                                    db.all_settings())
            values = {v for v, _ in allowed["options"] if v}
            if config["voice"] not in values and (
                    values or robotdial.voice_kind(profile) != "elevenlabs"):
                flash(request, f"The voice '{config['voice']}' doesn't fit this AI profile and "
                               "language, so the automatic choice is used. Pick a voice from "
                               "the list.", "error")
                config["voice"] = ""
        if config["model"] and config["model"] not in {v for v, _ in model_options(profile)}:
            flash(request, f"The model '{config['model']}' doesn't belong to this AI profile, so "
                           "the profile's model is used.", "error")
            config["model"] = ""
        config["allow_web_search"] = form_bool(form, "allow_web_search")
        config["mention_opt_out"] = form_bool(form, "mention_opt_out")
        config["introduce_as_assistant"] = form_bool(form, "introduce_as_assistant")
        config["record"] = form_bool(form, "record")
        if not config["goal"]:
            flash(request, "Describe the mission's goal: what should the AI achieve?", "error")
        if not config["on_behalf_of"]:
            flash(request, "Fill in on whose behalf the AI calls; it says so at the start of "
                           "every call.", "error")
        new_id = robotdial.save_mission(db, None if mid == "new" else int(mid), name, config)
        flash(request, f"Mission '{name}' saved.")
        return RedirectResponse(f"/robot/missions/{new_id}", 303)

    @app.post("/robot/missions/{mid}/delete")
    async def mission_delete(request: Request, mid: int):
        robotdial.delete_mission(db, mid)
        flash(request, "Mission deleted. Earlier runs keep their results.")
        return RedirectResponse("/robot", 303)

    @app.get("/robot/missions/{mid}/prompt", response_class=Response)
    async def mission_prompt(mid: int):
        """Preview the prompt the AI gets, for an example contact."""
        m = robotdial.mission(db, mid)
        if not m:
            raise HTTPException(404)
        example = {"name": "Jan Jansen", "company": "", "notes": ""}
        text = robotdial.build_instructions({"name": m["name"], **m["config"]}, example)
        return Response(text, media_type="text/plain; charset=utf-8")

    # ------------------------------------------------------------ phonebook
    @app.get("/robot/phonebook", response_class=HTMLResponse)
    async def phonebook(request: Request):
        return render(request, "robot_phonebook.html", contacts=robotdial.contacts(db))

    @app.post("/robot/phonebook/import")
    async def phonebook_import(request: Request):
        form = await request.form()
        text = form.get("csv") or ""
        upload = form.get("file")
        if upload is not None and hasattr(upload, "read"):
            raw = await upload.read()
            if raw:
                text += "\n" + raw.decode("utf-8-sig", errors="replace")
        added, problems = robotdial.import_contacts(db, text)
        flash(request, f"{added} contact(s) added." + (" Numbers already in the phonebook "
                                                       "were skipped." if text else ""))
        for p in problems[:10]:
            flash(request, f"Not added: {p}", "error")
        return RedirectResponse("/robot/phonebook", 303)

    @app.get("/robot/phonebook/{cid}", response_class=HTMLResponse)
    async def contact_edit(request: Request, cid: str):
        if cid == "new":
            c = {"id": None, "name": "", "number": "", "company": "", "notes": "",
                 "do_not_call": False}
        else:
            c = robotdial.contact(db, int(cid)) if cid.isdigit() else None
            if not c:
                raise HTTPException(404)
        history = db.query(
            "SELECT t.*, r.name AS run_name FROM rd_targets t JOIN rd_runs r ON r.id = t.run_id "
            "WHERE t.contact_id = ? ORDER BY t.id DESC LIMIT 20", (c["id"] or -1,))
        return render(request, "robot_contact.html", c=c, history=history,
                      outcomes=robotdial.OUTCOMES)

    @app.post("/robot/phonebook/{cid}")
    async def contact_save(request: Request, cid: str):
        form = await request.form()
        try:
            robotdial.save_contact(db, None if cid == "new" else int(cid), form.get("name"),
                                   form.get("number") or "", form.get("company") or "",
                                   form.get("notes") or "", form_bool(form, "do_not_call"))
        except ValueError as exc:
            flash(request, str(exc), "error")
            return RedirectResponse(f"/robot/phonebook/{cid}", 303)
        if form_bool(form, "do_not_call") and cid != "new":
            robotdial.set_do_not_call(db, int(cid))
        flash(request, "Contact saved.")
        return RedirectResponse("/robot/phonebook", 303)

    @app.post("/robot/phonebook/{cid}/delete")
    async def contact_delete(request: Request, cid: int):
        robotdial.delete_contact(db, cid)
        flash(request, "Contact deleted.")
        return RedirectResponse("/robot/phonebook", 303)

    # ----------------------------------------------------------------- runs
    @app.get("/robot/runs/new", response_class=HTMLResponse)
    async def run_new(request: Request):
        missions = robotdial.missions(db)
        mid = request.query_params.get("mission")
        return render(request, "robot_run_new.html", missions=missions,
                      chosen=int(mid) if mid and mid.isdigit() else None,
                      contacts=robotdial.contacts(db),
                      hours=robotdial.describe_hours(dialer.rules()), rules=dialer.rules(),
                      trunk_ok=asterisk.trunk_active(db.all_settings()))

    @app.post("/robot/runs")
    async def run_create(request: Request):
        form = await request.form()
        if not form_bool(form, "consent"):
            flash(request, "Confirm that the people you chose expect this call or have given "
                           "permission to be called.", "error")
            return RedirectResponse(f"/robot/runs/new?mission={form.get('mission_id') or ''}",
                                    303)
        try:
            ids = [int(x) for x in form.getlist("contact_ids")]
            run_id = robotdial.create_run(db, int(form.get("mission_id") or 0), ids,
                                          form.get("name") or "")
        except ValueError as exc:
            flash(request, f"Could not start: {exc}", "error")
            return RedirectResponse(f"/robot/runs/new?mission={form.get('mission_id') or ''}",
                                    303)
        manager.notify()
        flash(request, "Robot Dial started. It calls one person at a time within the calling "
                       "hours.")
        return RedirectResponse(f"/robot/runs/{run_id}", 303)

    @app.get("/robot/runs/{rid}", response_class=HTMLResponse)
    async def run_page(request: Request, rid: int):
        r = robotdial.run(db, rid)
        if not r:
            raise HTTPException(404)
        return render(request, "robot_run.html", r=r, targets=robotdial.targets(db, rid),
                      outcomes=robotdial.OUTCOMES, statuses=robotdial.TARGET_STATUSES,
                      dialer_status=dialer.status,
                      hours=robotdial.describe_hours(dialer.rules()))

    @app.post("/robot/runs/{rid}/{action}")
    async def run_action(request: Request, rid: int, action: str):
        r = robotdial.run(db, rid)
        if not r:
            raise HTTPException(404)
        if action == "pause" and r["status"] == "running":
            robotdial.set_run_status(db, rid, "paused")
        elif action == "resume" and r["status"] == "paused":
            robotdial.set_run_status(db, rid, "running")
        elif action == "cancel" and r["status"] in ("running", "paused"):
            robotdial.set_run_status(db, rid, "cancelled")
        elif action == "delete" and r["status"] not in ("running",):
            db.execute("DELETE FROM rd_targets WHERE run_id = ?", (rid,))
            db.execute("DELETE FROM rd_runs WHERE id = ?", (rid,))
            flash(request, "Run deleted. The calls stay in the call log.")
            return RedirectResponse("/robot", 303)
        manager.notify()
        return RedirectResponse(f"/robot/runs/{rid}", 303)

    @app.get("/robot/runs/{rid}/results.csv")
    async def run_csv(rid: int):
        r = robotdial.run(db, rid)
        if not r:
            raise HTTPException(404)
        return Response(robotdial.results_csv(db, rid), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition":
                                 f'attachment; filename="robot-dial-{rid}.csv"'})
