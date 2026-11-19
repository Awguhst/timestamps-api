"""Upload -> first minutes of audio, step by step -> Scribe -> transcript lines -> Claude -> show start.

The analysis window (``ANALYSIS_MINUTES``, 30) is transcribed in steps
(``ANALYSIS_STEP_MINUTES``, 15). The first step is transcribed and read; only
when the show has not started in it is the next step transcribed and the whole
transcript so far read again, until the show is found or the window is used up.
Most recordings therefore pay for 15 minutes of transcription, never for more
than 30.

Results are keyed by the SHA-256 of the uploaded bytes. Uploading the same file
again returns the stored result instantly (no provider cost); identical uploads
arriving while the first is still processing share its work; a client that
loses its connection can fetch the finished result later by id. Every
transcribed step and every pass's answer is stored as soon as it exists, so a
Claude failure never loses a paid transcription.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import logging
import math
import os
from pathlib import Path
import shutil
import time
from typing import Any, Callable
import uuid

from . import media, transcript
from .config import Settings
from .costs import EMPTY_COST, CostTracker, Media, billed_audio_seconds
from .detector import DetectionError, no_speech_result
from .elevenlabs import MODEL as STT_MODEL, TranscriptionError
from .uploads import Upload

log = logging.getLogger("program_start")
CACHE_VERSION = 3
Event = dict[str, Any]


class PipelineError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


@dataclass
class Job:
    task: asyncio.Task | None = None
    started: float = field(default_factory=time.monotonic)
    last: Event = field(default_factory=lambda: {"stage": "queued"})
    listeners: set[asyncio.Queue] = field(default_factory=set)

    def emit(self, event: Event):
        self.last = event
        for queue in self.listeners:
            queue.put_nowait(event)

    def listen(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue()
        queue.put_nowait(self.last)
        if self.task is not None and self.task.done():
            queue.put_nowait(None)  # finished before anyone listened (e.g. a cache hit)
        self.listeners.add(queue)
        return queue


class ResultCache:
    """Stored transcripts, pass answers and detections, one JSON file per recording.

    An entry is only reused for the analysis window and step it was made with:
    after a change of ``ANALYSIS_MINUTES`` or ``ANALYSIS_STEP_MINUTES`` the file
    is transcribed again."""

    def __init__(self, directory: Path, ttl_hours: int, limit_seconds: int, step_seconds: int):
        self.directory, self.ttl = directory, ttl_hours * 3600
        self.limit, self.step = limit_seconds, step_seconds

    @property
    def enabled(self) -> bool:
        return self.ttl > 0

    def _path(self, key: str) -> Path:
        return self.directory / f"{key}.json"

    def get(self, key: str) -> dict | None:
        if not self.enabled:
            return None
        path = self._path(key)
        try:
            if time.time() - path.stat().st_mtime > self.ttl:
                path.unlink(missing_ok=True)
                return None
            entry = json.loads(path.read_text(encoding="utf-8"))
            if (entry.get("version") != CACHE_VERSION or entry.get("limit") != self.limit
                    or entry.get("step") != self.step):
                return None
            return entry
        except (OSError, ValueError, AttributeError):
            return None

    def put(self, key: str, entry: dict):
        if not self.enabled:
            return
        self.directory.mkdir(parents=True, exist_ok=True)
        temporary = self._path(key).with_suffix(f".{os.getpid()}.tmp")
        temporary.write_text(json.dumps(entry, ensure_ascii=False), encoding="utf-8")
        temporary.replace(self._path(key))

    def sweep(self):
        if not self.directory.is_dir():
            return
        for path in self.directory.glob("*.json"):
            try:
                if not self.enabled or time.time() - path.stat().st_mtime > self.ttl:
                    path.unlink()
            except OSError:
                pass


class AnalysisService:
    def __init__(self, settings: Settings, transcriber, detector, costs=None):
        self.settings = settings
        self.transcriber = transcriber   # async (audio_path) -> Scribe JSON
        self.detector = detector         # .detect(segments, silences, analyzed, label, media) -> program_start
        self.costs = costs or CostTracker.from_settings(settings)   # what every provider request cost
        self.limit = settings.analysis_seconds
        self.step = min(settings.analysis_step_seconds, self.limit)
        self.count = math.ceil(self.limit / self.step)   # parts the window is transcribed in, at most
        self.cache = ResultCache(settings.data_dir / "cache", settings.cache_ttl_hours, self.limit, self.step)
        self.slots = asyncio.Semaphore(settings.max_concurrent_jobs)
        self.jobs: dict[str, Job] = {}   # "<sha>" -> the job every identical upload joins

    # ----- job management -------------------------------------------------
    def submit(self, upload: Upload) -> Job:
        """Start processing, or join an identical upload that is already running."""
        key = upload.sha256
        if key in self.jobs:
            shutil.rmtree(upload.path.parent, ignore_errors=True)
            return self.jobs[key]
        job = Job()
        job.task = task = asyncio.create_task(self._process(upload, job.emit))
        self.jobs[key] = job

        def finished(_):
            self.jobs.pop(key, None)
            for queue in job.listeners:
                queue.put_nowait(None)  # end-of-stream marker
            if not task.cancelled() and task.exception() is not None:
                error = task.exception()
                if not isinstance(error, PipelineError):
                    log.error("Processing failed unexpectedly", exc_info=error)
        task.add_done_callback(finished)
        return job

    def status(self, sha256: str) -> tuple[dict | None, Event | None]:
        """(stored entry or None, progress of a running job for this file or None)."""
        job = self.jobs.get(sha256)
        progress = {**job.last, "elapsed_seconds": round(time.monotonic() - job.started, 1)} if job else None
        return self.cache.get(sha256), progress

    # ----- the pipeline ---------------------------------------------------
    async def _process(self, upload: Upload, emit: Callable[[Event], None]) -> dict:
        started = time.perf_counter()
        since = CostTracker.now()   # provider requests recorded from here on are this request's
        timings: dict[str, int] = {}

        def lap(name: str, since: float) -> float:
            now = time.perf_counter()
            timings[name] = timings.get(name, 0) + round((now - since) * 1000)
            return now

        job = uuid.uuid4().hex[:16]   # names this run's provider requests in the spending records
        try:
            entry = self.cache.get(upload.sha256)
            if entry is None or entry.get("detection") is None:
                entry = await self._analyze(upload, entry, emit, lap, job)
            timings["total"] = round((time.perf_counter() - started) * 1000)
            cost = self.costs.cost_of(upload.sha256, since)
            cached = cost["request"]["requests"] == 0   # nothing was paid for: everything came from the store
            result = build_result(entry, cached, timings, upload.filename, cost, None if cached else job)
            start = result["program_start"]
            log.info("id=%s job=%s size=%d analysed=%.1fs passes=%d cached=%s start=%s title=%r cost=$%.4f timings=%s",
                     upload.sha256[:12], job, upload.size, result["analyzed_seconds"], result["passes"], cached,
                     start["timestamp"] if start["found"] else "not found", start["title"],
                     cost["request"]["usd"], timings)
            return result
        finally:
            shutil.rmtree(upload.path.parent, ignore_errors=True)

    async def _analyze(self, upload: Upload, entry: dict | None, emit, lap, job: str) -> dict:
        """Transcribe the window step by step and read it after each step until the show is found."""
        sha = upload.sha256
        mark = time.perf_counter()
        emit({"stage": "queued"})
        async with self.slots:
            emit({"stage": "probing"})
            try:
                info = await asyncio.to_thread(media.probe, upload.path)
                if entry is None:
                    entry = {"version": CACHE_VERSION, "id": sha, "filename": upload.filename,
                             "media_type": info.media_type, "duration": info.duration or 0.0,
                             "limit": self.limit, "step": self.step, "parts": [], "passes": [], "detection": None}
                emit({"stage": "extracting"})
                # Every part that is not transcribed yet is extracted now, so the
                # upload can be deleted before the long remote steps begin.
                audio = await asyncio.to_thread(self._extract_parts, upload, entry)
            except media.MediaError as exc:
                raise PipelineError(exc.status, str(exc)) from None
            upload.path.unlink(missing_ok=True)
            mark = lap("extract", mark)

        found = no_speech_result()
        used = 0
        for index in range(self.count):
            if index < len(entry["parts"]):
                part = entry["parts"][index]
            elif index in audio:
                async with self.slots:
                    part = await self._transcribe_part(upload, entry, index, *audio[index], emit, lap, job)
                entry["parts"].append(part)
                self.cache.put(sha, entry)
            else:
                break   # the recording ended before this part
            used = index + 1
            if index < len(entry["passes"]) and entry["passes"][index] is not None:
                found = entry["passes"][index]   # this pass was answered in an earlier request
            else:
                found = await self._detect(upload, entry, used, emit, lap, job)
                entry["passes"] = (entry["passes"] + [None] * (used - len(entry["passes"])))[:used - 1] + [found]
                self.cache.put(sha, entry)
            if found["found"]:
                break
        parts = entry["parts"][:used]
        spoke = any(s["kind"] == "speech" for part in parts for s in part["segments"])
        entry["detection"] = {"status": "complete" if spoke else "skipped",
                              "model": self.detector.model if spoke else None,
                              "program_start": found, "passes": used}
        self.cache.put(sha, entry)
        return entry

    def _extract_parts(self, upload: Upload, entry: dict) -> dict[int, tuple[Path, float]]:
        """Extract every part of the window that is not transcribed yet; stops where the recording ends."""
        audio: dict[int, tuple[Path, float]] = {}
        for index in range(self.count):
            start = index * self.step
            length = min(self.step, self.limit - start)
            if index < len(entry["parts"]):
                if entry["parts"][index]["duration"] < length - 0.5:
                    break   # the recording ended inside an already transcribed part
                continue
            path = upload.path.with_name(f"audio-{index + 1}.mp3")
            try:
                # Only this part is decoded, sent to Scribe and billed. Its length is
                # measured on the extracted audio, never trusted from the file.
                duration = media.extract_audio(upload.path, path, length, start_seconds=start)
            except media.MediaError:
                if index == 0:
                    raise
                break   # the recording ends before this part
            audio[index] = (path, duration)
            if duration < length - 0.5:
                break
        return audio

    async def _transcribe_part(self, upload: Upload, entry: dict, index: int, audio: Path, duration: float,
                               emit, lap, job: str) -> dict:
        mark = time.perf_counter()
        start = index * self.step
        span = {"step": index + 1, "from_seconds": start, "to_seconds": round(start + duration, 1)}
        emit({"stage": "transcribing", "pass": index + 1, **{k: v for k, v in span.items() if k != "step"},
              "analyzed_seconds": round(start + duration, 1)})
        # The silences are measured while Scribe works (seconds of CPU, no cost)
        # and kept with the transcript, so the detection never needs the media again.
        silence_scan = asyncio.create_task(asyncio.to_thread(self._silences, audio))
        try:
            scribe = await self.transcriber(audio)
        except TranscriptionError as exc:
            silence_scan.cancel()
            raise PipelineError(exc.status, self.settings.redact(str(exc))) from None
        silences = await silence_scan
        lap("transcribe", mark)
        # Paid now, whatever happens next: recorded before the transcript is parsed.
        seconds, source = billed_audio_seconds(scribe, duration)
        self.costs.record_transcription(
            Media(upload.sha256, upload.filename, max(entry["duration"], start + duration), job),
            STT_MODEL, seconds, source, detail=span)
        try:
            segments = transcript.segments(scribe)
        except ValueError as exc:
            raise PipelineError(422, f"The transcript could not be read: {exc}") from None
        language = scribe.get("language_code") if isinstance(scribe.get("language_code"), str) else None
        return {"start": start, "duration": duration, "language": language or self.settings.language_code,
                "segments": [{**s, "start": round(s["start"] + start, 3), "end": round(s["end"] + start, 3)}
                             for s in segments],
                "silences": [[round(a + start, 3), round(b + start, 3)] for a, b in silences]}

    @staticmethod
    def _silences(audio: Path) -> list[list[float]]:
        try:
            return [list(pair) for pair in media.detect_silences(audio)]
        except media.MediaError as exc:
            log.warning("Silence detection skipped: %s", exc)
            return []

    async def _detect(self, upload: Upload, entry: dict, used: int, emit, lap, job: str) -> dict:
        """Read the transcript of the first ``used`` parts; raises PipelineError when Claude fails."""
        mark = time.perf_counter()
        parts = entry["parts"][:used]
        analyzed = parts[-1]["start"] + parts[-1]["duration"]
        segments = [s for part in parts for s in part["segments"]]
        if not any(s["kind"] == "speech" for s in segments):
            return no_speech_result()   # nothing to read: no Claude request
        emit({"stage": "detecting", "pass": used, "analyzed_seconds": round(analyzed, 1)})
        silences = [pair for part in parts for pair in part["silences"]]
        try:
            return await self.detector.detect(segments, silences, analyzed, label=upload.sha256[:16],
                                              media=Media(upload.sha256, upload.filename,
                                                          max(entry["duration"], analyzed), job),
                                              detail={"pass": used, "analyzed_seconds": round(analyzed, 1)})
        except DetectionError as exc:
            raise PipelineError(502, self.settings.redact(str(exc))) from None
        except Exception:
            log.exception("Show start detection failed unexpectedly")
            raise PipelineError(502, "Show start detection failed unexpectedly.") from None
        finally:
            lap("detect", mark)


def build_result(entry: dict, cached: bool, timings: dict[str, int], filename: str | None = None,
                 cost: dict | None = None, job: str | None = None) -> dict:
    detection = entry["detection"]
    parts = entry["parts"][:detection["passes"]]
    segments = [s for part in parts for s in part["segments"]]
    analyzed = parts[-1]["start"] + parts[-1]["duration"] if parts else 0.0
    duration = max(entry.get("duration") or 0.0, analyzed)   # the file's own claim, at least what was analysed
    return {
        "id": entry["id"],
        "job": job,
        "filename": filename or entry.get("filename") or "upload",
        "media_type": entry["media_type"],
        "duration_seconds": round(duration, 3) if duration else None,
        "analyzed_seconds": round(analyzed, 3),
        "analysis_limit_seconds": entry["limit"],
        "analysis_step_seconds": entry["step"],
        "passes": detection["passes"],
        "program_start": detection["program_start"],
        "detection": {"status": detection["status"], "model": detection["model"]},
        "transcript": {"language": parts[0]["language"] if parts else None,
                       "utterances": sum(1 for s in segments if s["kind"] == "speech"),
                       "sounds": sum(1 for s in segments if s["kind"] == "sound"),
                       "speech_seconds": transcript.speech_seconds(segments)},
        "cached": cached,
        "cost": cost or EMPTY_COST,
        "timings_ms": timings,
    }
