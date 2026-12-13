"""Audio recordings of calls.

The call session already has both sides of the conversation as 8 kHz PCM: the
caller's audio from Asterisk and the AI's audio that is played to them. The
recorder lines both up on one timeline and saves a stereo WAV file: the person
called on the left, the AI on the right.
"""

from __future__ import annotations

import logging
import time
import wave
from pathlib import Path

import numpy as np

from . import audio

log = logging.getLogger("aiphone.recording")

CALLER, AI = 0, 1
MAX_SECONDS = 3 * 3600  # never grow beyond this, whatever happens


def recordings_dir(db) -> Path:
    return Path(db.path).parent / "recordings"


def recording_path(db, uuid: str) -> Path | None:
    """The recording of a call, if there is one."""
    if not uuid or "/" in uuid or ".." in uuid:
        return None
    path = recordings_dir(db) / f"{uuid}.wav"
    return path if path.is_file() else None


class Recorder:
    def __init__(self, path: Path):
        self.path = path
        self.start = time.monotonic()
        self.tracks = [bytearray(), bytearray()]

    def add(self, track: int, pcm: bytes) -> None:
        """Add audio to a track at the current time; silence fills any gap."""
        buf = self.tracks[track]
        now = int((time.monotonic() - self.start) * audio.SAMPLE_RATE) * 2
        if now > MAX_SECONDS * audio.SAMPLE_RATE * 2:
            return
        gap = now - len(pcm) - len(buf)
        if gap > audio.SAMPLE_RATE // 5 * 2:  # more than 100 ms behind: insert silence
            buf.extend(b"\x00" * (gap - gap % 2))
        buf.extend(pcm)

    def save(self) -> Path | None:
        n = max(len(t) for t in self.tracks) // 2
        if n < audio.SAMPLE_RATE // 2:  # less than half a second: nothing to keep
            return None
        stereo = np.zeros((n, 2), dtype="<i2")
        for i, t in enumerate(self.tracks):
            data = np.frombuffer(bytes(t[: len(t) - len(t) % 2]), dtype="<i2")
            stereo[: len(data), i] = data
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        with wave.open(str(tmp), "wb") as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(audio.SAMPLE_RATE)
            w.writeframes(stereo.tobytes())
        tmp.replace(self.path)
        log.info("Saved recording %s (%d s)", self.path.name, n // audio.SAMPLE_RATE)
        return self.path


def purge(db, keep_days: int) -> int:
    """Delete recordings older than ``keep_days`` and those whose call is gone."""
    folder = recordings_dir(db)
    if not folder.is_dir():
        return 0
    known = {r["uuid"] for r in db.query("SELECT uuid FROM calls")}
    cutoff = time.time() - keep_days * 86400 if keep_days > 0 else None
    removed = 0
    for f in folder.glob("*.wav"):
        if f.stem not in known or (cutoff and f.stat().st_mtime < cutoff):
            f.unlink(missing_ok=True)
            removed += 1
    return removed
