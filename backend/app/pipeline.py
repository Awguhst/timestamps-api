"""Upload -> the recording's audio -> Scribe -> transcript -> Claude -> show start.

The whole recording is transcribed, in one go, and Claude reads all of it once.
The recordings are made around the time the show was announced to start: by
default that moment is the middle of the recording (``anchor`` overrides it),
and Claude is told it. ``ANALYSIS_MINUTES`` (240) is only a safety ceiling: of
a recording longer than that, that much around the anchor is transcribed.

Results are keyed by the SHA-256 of the uploaded bytes. Uploading the same file
again returns the stored result instantly (no provider cost); identical uploads
arriving while the first is still processing share its work; a client that
loses its connection can fetch the finished result later by id. The transcript
is stored as soon as it exists, so a Claude failure never loses a paid
transcription.

A request may say which show it wants with keywords, and when the show was
announced. Claude's answer belongs to both: the same file asked about another
show or another moment keeps its paid transcript and is only read again.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import logging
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
CACHE_VERSION = 5   # 5: the whole recording in one part (earlier entries hold 15-minute steps)
MIN_WINDOW_SECONDS = 1.0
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
    """Stored transcripts, answers and detections, one JSON file per recording.

    An entry is only reused for the ceiling it was made with: after a change of
    ``ANALYSIS_MINUTES`` the file is transcribed again."""

    def __init__(self, directory: Path, ttl_hours: int, limit_seconds: int):
        self.directory, self.ttl = directory, ttl_hours * 3600
        self.limit = limit_seconds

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
            if entry.get("version") != CACHE_VERSION or entry.get("limit") != self.limit:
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
        self.detector = detector         # .detect(segments, silences, window, anchor, label, media, detail, wanted)
        self.costs = costs or CostTracker.from_settings(settings)   # what every provider request cost
        self.limit = settings.analysis_seconds
        self.cache = ResultCache(settings.data_dir / "cache", settings.cache_ttl_hours, self.limit)
        self.slots = asyncio.Semaphore(settings.max_concurrent_jobs)
        self.jobs: dict[str, Job] = {}   # "<sha>:<anchor>:<keywords>" -> the job every identical upload joins

    # ----- job management -------------------------------------------------
    def submit(self, upload: Upload, anchor: float | None = None, wanted: str | None = None) -> Job:
        """Start processing, or join an identical upload (same file, anchor and keywords) that is already
        running. ``wanted`` holds the keywords for the show to find; None means the show that begins around the anchor."""
        key = f"{upload.sha256}:{'mid' if anchor is None else round(anchor, 3)}:{wanted or ''}"
        if key in self.jobs:
            shutil.rmtree(upload.path.parent, ignore_errors=True)
            return self.jobs[key]
        job = Job()
        job.task = task = asyncio.create_task(self._process(upload, anchor, wanted, job.emit))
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
        job = next((job for key, job in self.jobs.items() if key.startswith(sha256 + ":")), None)
        progress = {**job.last, "elapsed_seconds": round(time.monotonic() - job.started, 1)} if job else None
        return self.cache.get(sha256), progress

    # ----- the pipeline ---------------------------------------------------
    async def _process(self, upload: Upload, anchor: float | None, wanted: str | None,
                       emit: Callable[[Event], None]) -> dict:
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
            at = None if entry is None else entry["duration"] / 2 if anchor is None else anchor
            if entry is not None and abs(entry["anchor"] - at) > 0.5:
                if at <= entry["duration"] and entry["windows"] == self.windows(at, entry["duration"]):
                    # Announced at another moment: the same transcript, read again.
                    entry = {**entry, "anchor": round(at, 3), "passes": [], "detection": None}
                else:
                    entry = None   # another part of a long recording (or an impossible anchor): start over
            if entry is not None and entry.get("wanted") != wanted:
                # Asked about another show: the paid transcripts stay, Claude reads them again.
                entry = {**entry, "wanted": wanted, "passes": [], "detection": None}
            if entry is None or entry.get("detection") is None:
                entry = await self._analyze(upload, entry, anchor, wanted, emit, lap, job)
            timings["total"] = round((time.perf_counter() - started) * 1000)
            cost = self.costs.cost_of(upload.sha256, since)
            cached = cost["request"]["requests"] == 0   # nothing was paid for: everything came from the store
            result = build_result(entry, cached, timings, upload.filename, cost, None if cached else job)
            start = result["program_start"]
            log.info("id=%s job=%s size=%d anchor=%.1fs keywords=%r analysed=%.1fs passes=%d cached=%s start=%s "
                     "title=%r cost=$%.4f timings=%s", upload.sha256[:12], job, upload.size,
                     result["anchor_seconds"], wanted, result["analyzed_seconds"], result["passes"], cached,
                     start["timestamp"] if start["found"] else start["status"], start["title"],
                     cost["request"]["usd"], timings)
            return result
        finally:
            shutil.rmtree(upload.path.parent, ignore_errors=True)

    def windows(self, anchor: float, duration: float) -> list[list[float]]:
        """What is transcribed, as a list of one part: the whole recording, or, when it
        is longer than the ceiling, the ceiling's worth around the anchor."""
        if duration <= self.limit:
            start, end = 0.0, duration
        else:
            start = min(max(0.0, anchor - self.limit / 2), duration - self.limit)
            end = start + self.limit
        return [[round(start, 3), round(end, 3)]] if end - start >= MIN_WINDOW_SECONDS else []

    async def _analyze(self, upload: Upload, entry: dict | None, anchor: float | None, wanted: str | None,
                       emit, lap, job: str) -> dict:
        """Transcribe the recording (unless its transcript is stored) and have Claude read it."""
        sha = upload.sha256
        mark = time.perf_counter()
        emit({"stage": "queued"})
        async with self.slots:
            emit({"stage": "probing"})
            try:
                info = await asyncio.to_thread(media.probe, upload.path)
                # The anchor is the middle of the recording, so its length has to be
                # exact: it is measured by decoding, never trusted from the container.
                duration = await asyncio.to_thread(media.measure_duration, upload.path)
                if entry is None:
                    at = duration / 2 if anchor is None else anchor
                    if at > duration:
                        raise PipelineError(422, f"The anchor ({at:.1f} s) lies beyond the end of the recording "
                                                 f"({duration:.1f} s).")
                    entry = {"version": CACHE_VERSION, "id": sha, "filename": upload.filename,
                             "media_type": info.media_type, "duration": duration, "anchor": round(at, 3),
                             "limit": self.limit, "windows": self.windows(at, duration),
                             "wanted": wanted, "parts": [], "passes": [], "detection": None}
                emit({"stage": "extracting"})
                # The audio that is not transcribed yet is extracted now, so the
                # upload can be deleted before the long remote steps begin.
                audio = await asyncio.to_thread(self._extract_parts, upload, entry)
            except media.MediaError as exc:
                raise PipelineError(exc.status, str(exc)) from None
            upload.path.unlink(missing_ok=True)
            mark = lap("extract", mark)

        found = no_speech_result()
        used = 0
        for index in range(len(entry["windows"])):
            if index < len(entry["parts"]):
                part = entry["parts"][index]
            elif index in audio:
                async with self.slots:
                    part = await self._transcribe_part(upload, entry, index, *audio[index], emit, lap, job)
                entry["parts"].append(part)
                self.cache.put(sha, entry)
            else:
                break   # this part could not be extracted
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
        """Extract every part of the window that is not transcribed yet."""
        audio: dict[int, tuple[Path, float]] = {}
        for index, (start, end) in enumerate(entry["windows"]):
            if index < len(entry["parts"]):
                continue
            path = upload.path.with_name(f"audio-{index + 1}.mp3")
            try:
                # Only this part is decoded, sent to Scribe and billed. Its length is
                # measured on the extracted audio, never trusted from the file.
                audio[index] = (path, media.extract_audio(upload.path, path, end - start, start_seconds=start))
            except media.MediaError:
                if not audio and not entry["parts"]:
                    raise
        return audio

    async def _transcribe_part(self, upload: Upload, entry: dict, index: int, audio: Path, duration: float,
                               emit, lap, job: str) -> dict:
        mark = time.perf_counter()
        start = entry["windows"][index][0]
        span = {"step": index + 1, "from_seconds": start, "to_seconds": round(start + duration, 1)}
        emit({"stage": "transcribing", "pass": index + 1, "from_seconds": start, "to_seconds": span["to_seconds"]})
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
        self.costs.record_transcription(Media(upload.sha256, upload.filename, entry["duration"], job),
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
        window = (min(p["start"] for p in parts), max(p["start"] + p["duration"] for p in parts))
        segments = sorted((s for part in parts for s in part["segments"]), key=lambda s: (s["start"], s["end"]))
        if not any(s["kind"] == "speech" for s in segments):
            return no_speech_result()   # nothing to read: no Claude request
        emit({"stage": "detecting", "pass": used, "from_seconds": round(window[0], 1),
              "to_seconds": round(window[1], 1)})
        silences = sorted(pair for part in parts for pair in part["silences"])
        try:
            return await self.detector.detect(segments, silences, window, entry["anchor"], label=upload.sha256[:16],
                                              media=Media(upload.sha256, upload.filename, entry["duration"], job),
                                              detail={"pass": used, "from_seconds": round(window[0], 1),
                                                      "to_seconds": round(window[1], 1)},
                                              wanted=entry.get("wanted"))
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
    return {
        "id": entry["id"],
        "job": job,
        "filename": filename or entry.get("filename") or "upload",
        "media_type": entry["media_type"],
        "duration_seconds": round(entry["duration"], 3),
        "anchor_seconds": entry["anchor"],
        "keywords": entry.get("wanted"),
        "analyzed_from_seconds": round(min(p["start"] for p in parts), 3) if parts else None,
        "analyzed_to_seconds": round(max(p["start"] + p["duration"] for p in parts), 3) if parts else None,
        "analyzed_seconds": round(sum(p["duration"] for p in parts), 3),
        "analysis_limit_seconds": entry["limit"],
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
