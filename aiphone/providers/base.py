"""Base class for AI providers."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from .. import localinfo, phonetools, robotdial

if TYPE_CHECKING:
    from ..call import CallSession

END_CALL_DESCRIPTION = (
    "Hang up the phone. Use this only after you have said goodbye, when the caller "
    "wants to end the call or the conversation is clearly finished."
)


class Provider:
    def __init__(self, call: "CallSession"):
        self.call = call
        self.config: dict[str, Any] = call.config
        self.settings: dict[str, Any] = call.settings
        self.log = logging.getLogger(f"aiphone.{type(self).__name__}")

    def require_key(self, name: str, label: str) -> str:
        key = (self.settings.get(name) or "").strip()
        if not key:
            raise RuntimeError(f"No {label} API key configured (Settings page)")
        return key

    @property
    def web_search(self) -> bool:
        return bool(self.config.get("allow_web_search", True))

    @property
    def schedules(self) -> bool:
        return phonetools.enabled(self.config)

    @property
    def mission(self) -> bool:
        """A Robot Dial call: the AI calls someone to achieve a mission."""
        req = self.call.info.request or {}
        return req.get("mode") == "mission" and bool(req.get("robot"))

    def tool_definitions(self) -> list[dict[str, Any]]:
        """Tools that AI-Phone runs itself: [{name, description, parameters}]."""
        tools: list[dict[str, Any]] = []
        if self.schedules and not self.mission:
            tools += phonetools.definitions(self.settings)
        if self.mission:
            tools += robotdial.tool_definitions()
        return tools

    def is_local_tool(self, name: str) -> bool:
        return name in phonetools.NAMES or name in robotdial.TOOL_NAMES

    def run_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Run one of the schedule or mission tools for this call."""
        self.log.info("Tool %s %s", name, args)
        if name in robotdial.TOOL_NAMES:
            if not self.mission:
                return {"error": f"{name} is only available on Robot Dial calls"}
            return robotdial.run_tool(self.call, name, args)
        if self.mission:
            return {"error": f"{name} is not available on this call"}
        return phonetools.run(self.call, name, args)

    def instructions(self) -> str:
        """System prompt, extended with the date, the location, web search and
        outbound-call context."""
        if self.mission:
            text = (self.call.info.request.get("instructions") or "").strip()
            return text + "\n\n" + localinfo.prompt_context(self.settings, self.web_search)
        text = (self.config.get("instructions") or "").strip()
        text += "\n\n" + localinfo.prompt_context(self.settings, self.web_search)
        if self.schedules:
            text += "\n\n" + phonetools.PROMPT
        req = self.call.info.request
        if req:
            if req.get("mode") == "message":
                text += ("\n\nYou placed this call to deliver a message, which you have "
                         "already read out. Answer follow-up questions briefly.")
            else:
                text += ("\n\nYou are placing this call; the person just picked up the phone. "
                         f"Reason for the call: {req.get('text') or 'a friendly chat'}")
        return text

    async def start(self) -> None:
        raise NotImplementedError

    async def on_audio(self, pcm16_8k: bytes) -> None:
        raise NotImplementedError

    async def on_dtmf(self, digit: str) -> None:
        return None

    async def close(self) -> None:
        return None
