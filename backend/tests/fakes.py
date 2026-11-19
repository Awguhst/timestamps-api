"""Offline stand-ins for ElevenLabs and Anthropic: tests never spend credits."""
import asyncio
import json
from types import SimpleNamespace

import anthropic
import httpx2

from app import media
from app.config import DEFAULT_MODEL

BULGARIAN = "Здравейте на всички! Днес ще играем една много интересна игра. Хайде да започваме."


def scribe(text: str = BULGARIAN, step: float = 0.2, offset: float = 0.0, language: str = "bul") -> dict:
    """A Scribe response: one word every ``step`` seconds from ``offset``."""
    return {"language_code": language, "words": [
        {"type": "word", "text": word, "start": round(offset + i * step, 3), "end": round(offset + i * step + 0.15, 3),
         "speaker_id": "speaker_0"} for i, word in enumerate(text.split())]}


class FakeTranscriber:
    def __init__(self, result=None, error=None):
        self.result, self.error, self.calls = result if result is not None else scribe(), error, []
        self.durations = []   # length of every audio file sent, as measured by FFprobe

    async def __call__(self, audio_path):
        self.calls.append(audio_path)
        assert audio_path.stat().st_size > 0
        self.durations.append(media.probe(audio_path).duration)
        if self.error:
            raise self.error
        return self.result


def claude_json(payload, *, model=DEFAULT_MODEL, stop_reason="end_turn", input_tokens=500, output_tokens=100,
                thinking=True):
    """A Messages response whose text block is ``payload`` as JSON (after an empty thinking block)."""
    content = [SimpleNamespace(type="thinking", thinking="")] if thinking else []
    content.append(SimpleNamespace(type="text", text=json.dumps(payload, ensure_ascii=False)))
    return SimpleNamespace(
        model=model, stop_reason=stop_reason,
        usage=SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens,
                              cache_creation_input_tokens=None, cache_read_input_tokens=None),
        content=content)


def answer(line=2, *, status=None, title="Шоу", keywords=("реалити", "игра"), **extra):
    """What Claude answers: the show starts on ``line``, or ``status`` says why there is no line
    (``already_running`` or ``not_started``)."""
    status = status or ("starts_here" if line is not None else "not_started")
    return claude_json({"status": status, "program_first_line": line if status == "starts_here" else None,
                        "title": title, "keywords": list(keywords)}, **extra)


def api_error(cls, status: int):
    response = httpx2.Response(status, request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"))
    return cls("simulated", response=response, body=None)


class FakeAnthropic:
    """Mimics ``AsyncAnthropic().messages.create``; ``handler(request)`` returns or raises.

    ``latency`` makes each call wait like a real network request, so concurrency
    and cancellation behave as they do in production.
    """

    def __init__(self, handler=None, latency: float = 0.0):
        self.handler = handler or (lambda request: answer(2))
        self.latency, self.calls = latency, []
        self.messages = SimpleNamespace(create=self._create)

    async def _create(self, **request):
        self.calls.append(request)
        if self.latency:
            await asyncio.sleep(self.latency)
        result = self.handler(request)
        if isinstance(result, Exception):
            raise result
        return result

    async def close(self):
        pass


__all__ = ["BULGARIAN", "DEFAULT_MODEL", "FakeAnthropic", "FakeTranscriber", "answer", "anthropic", "api_error",
           "claude_json", "scribe"]
