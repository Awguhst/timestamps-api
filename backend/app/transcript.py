"""Scribe word timestamps -> timed utterances and tagged sounds: the lines Claude reads.

Speech is grouped into short utterances, split at pauses, speaker changes and
sentence ends, each timed by its first word. The sounds Scribe tags
("(music)", "(applause)") are kept as separate items, because title music or
applause often marks the moment a programme begins. Nothing here is formatted
for display: the text is only ever shown to Claude, numbered and timed.
"""
from __future__ import annotations

import math
import re

PAUSE_SPLIT = 0.65      # a pause this long between two words ends an utterance
SENTENCE_SPLIT = 1.2    # an utterance at least this long ends at a sentence end
MAX_SECONDS = 7.0       # longest utterance
MAX_CHARS = 140
TERMINATORS = (".", "!", "?", "…")


def _number(value: object, label: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a finite number.")
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{label} must be a finite number.") from exc
    if not math.isfinite(result):
        raise ValueError(f"{label} must be a finite number.")
    return result


def _clean(text: str) -> str:
    # Remove control characters without discarding Cyrillic or punctuation.
    return " ".join("".join(c for c in text if c >= " ").split())


def _join(words: list[dict]) -> str:
    text = " ".join(word["text"] for word in words)
    text = re.sub(r"\s+([,.;:!?\)\]\}])", r"\1", text)
    return re.sub(r"([\(\[\{])\s+", r"\1", text)


def parse(response: object) -> tuple[list[dict], list[dict]]:
    """(words, tagged sounds) of a Scribe response, each in time order."""
    if not isinstance(response, dict) or not isinstance(response.get("words"), list):
        raise ValueError("ElevenLabs returned no word-level timestamps.")
    words: list[dict] = []
    events: list[dict] = []
    for entry in response["words"]:
        if not isinstance(entry, dict) or entry.get("type") not in ("word", "audio_event"):
            continue
        text = _clean(str(entry.get("text", "")))
        if not text:
            continue
        start = _number(entry.get("start"), "Word start")
        end = _number(entry.get("end"), "Word end")
        if start < 0 or end < start:
            raise ValueError("ElevenLabs returned invalid word timestamps.")
        if entry["type"] == "word":
            words.append({"start": start, "end": end, "text": text, "speaker_id": entry.get("speaker_id")})
        else:
            events.append({"start": start, "end": end, "text": text.strip("()[] ").lower() or "sound"})
    words.sort(key=lambda word: (word["start"], word["end"]))
    events.sort(key=lambda event: (event["start"], event["end"]))
    return words, events


def utterances(words: list[dict]) -> list[dict]:
    """Group words into utterances: ``{"kind": "speech", "start", "end", "text"[, "speaker"]}``."""
    groups: list[list[dict]] = []
    current: list[dict] = []
    for word in words:
        if current:
            previous = current[-1]
            text = _join(current)
            speaker_change = (previous["speaker_id"] is not None and word["speaker_id"] is not None
                              and previous["speaker_id"] != word["speaker_id"])
            split = (word["start"] - previous["end"] >= PAUSE_SPLIT or speaker_change
                     or word["end"] - current[0]["start"] > MAX_SECONDS
                     or len(text) + 1 + len(word["text"]) > MAX_CHARS
                     or (text.endswith(TERMINATORS) and previous["end"] - current[0]["start"] >= SENTENCE_SPLIT))
            if split:
                groups.append(current)
                current = []
        current.append(word)
    if current:
        groups.append(current)
    result = []
    for group in groups:
        item = {"kind": "speech", "start": round(group[0]["start"], 3),
                "end": round(max(word["end"] for word in group), 3), "text": _join(group)}
        speakers = {word["speaker_id"] for word in group}
        if len(speakers) == 1 and group[0]["speaker_id"] is not None:
            item["speaker"] = str(group[0]["speaker_id"])
        result.append(item)
    return result


def segments(response: object) -> list[dict]:
    """Utterances (``kind: speech``) and tagged sounds (``kind: sound``) in time order."""
    words, events = parse(response)
    items = utterances(words) + [{"kind": "sound", "start": round(e["start"], 3), "end": round(e["end"], 3),
                                  "text": e["text"]} for e in events]
    items.sort(key=lambda item: (item["start"], item["end"]))
    return items


def speech_seconds(items: list[dict]) -> float:
    return round(sum(item["end"] - item["start"] for item in items if item["kind"] == "speech"), 1)
