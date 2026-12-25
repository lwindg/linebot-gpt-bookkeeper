# -*- coding: utf-8 -*-
"""Guards that keep accidental recordings from turning into bookings.

Given silence, the bookkeeping prompt makes Gemini invent both an entry and a
matching transcript, so the transcript alone cannot prove that anyone spoke.
Two independent checks are used instead: local loudness, and agreement with a
second transcription whose prompt contains no bookkeeping context.
"""

from __future__ import annotations

import logging
import re
import subprocess
import tempfile
from difflib import SequenceMatcher

logger = logging.getLogger(__name__)

# Only near-digital silence; quiet speech peaks well above this.
SILENCE_PEAK_DB = -45.0
MIN_TRANSCRIPT_SIMILARITY = 0.4

TRANSCRIBE_PROMPT = """You are a speech detector and verbatim transcriber. Judge only what is audible in the clip.
The clip may contain no speech at all: silence, hiss, rustling, breathing, or handling noise.
Never guess, complete, or invent words. If you cannot clearly hear a human voice saying words, has_speech is false and transcript is "".
Output JSON only: {"has_speech": true or false, "transcript": "verbatim Traditional Chinese transcript, or empty string"}"""

_PEAK_RE = re.compile(r"max_volume:\s*(-?[\d.]+|-inf) dB")
_PUNCT_RE = re.compile(r"[\W_]+")
_NUMBER_RE = re.compile(r"[\d零〇一二兩三四五六七八九十百千萬元塊]+")


def measure_peak_db(audio_bytes: bytes) -> float | None:
    """Return the clip's peak level in dBFS, or None when it cannot be measured."""
    try:
        # A real file, because m4a metadata is often at the end and needs seeking.
        with tempfile.NamedTemporaryFile(suffix=".audio") as tmp:
            tmp.write(audio_bytes)
            tmp.flush()
            proc = subprocess.run(
                ["ffmpeg", "-hide_banner", "-nostdin", "-i", tmp.name, "-vn", "-af", "volumedetect", "-f", "null", "-"],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=10,
            )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Audio loudness check skipped: %s", exc)
        return None
    match = _PEAK_RE.search(proc.stderr)
    return float(match.group(1)) if match else None


def is_silent(audio_bytes: bytes) -> bool:
    peak = measure_peak_db(audio_bytes)
    return peak is not None and peak < SILENCE_PEAK_DB


def transcripts_agree(first: str, second: str) -> bool:
    """Compare wording, ignoring numbers, which are written inconsistently (180 / 一百八)."""
    a, b = (_PUNCT_RE.sub("", t or "").lower() for t in (first, second))
    if not a or not b:
        return False
    a_words, b_words = _NUMBER_RE.sub("", a), _NUMBER_RE.sub("", b)
    if a_words and b_words:
        a, b = a_words, b_words
    return SequenceMatcher(None, a, b, autojunk=False).ratio() >= MIN_TRANSCRIPT_SIMILARITY
