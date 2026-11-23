"""Programme Start API: upload a recording of a TV broadcast, get the time the programme begins."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
import json
import logging
import secrets
import shutil
import time
from typing import Literal
import uuid

from fastapi import FastAPI, HTTPException, Path, Query, Request, Security
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from . import __version__, media
from .config import Settings
from .costs import CostTracker
from .detector import ProgramStartDetector
from .elevenlabs import Transcriber
from .pipeline import AnalysisService, Job, PipelineError, build_result
from .uploads import Upload, receive_upload

log = logging.getLogger("program_start")
HEARTBEAT_SECONDS = 15
SHA256 = r"^[0-9a-f]{64}$"

DESCRIPTION = """
Upload a recording of a television broadcast and receive **the exact time the show starts**, its name
and a few keywords: where the adverts, promos, news or the tail of the previous programme end and the
show itself begins.

```bash
curl -X POST "$BASE_URL/v1/program-start" -H "X-API-Key: $API_KEY" -F "file=@recording.mp4"
```

**Analysed around the announced start, step by step.** The recordings are made around the time the
show was announced: by default that moment is the middle of the recording (`?anchor=<seconds>`
overrides it). The `ANALYSIS_STEP_MINUTES` (15) of audio after it are extracted, transcribed with
ElevenLabs Scribe v2 and read by Claude, which names the transcript line where the show begins. Only
if the show is already under way there, or has not started, is the step before the anchor transcribed
too and the whole transcript read again, within `ANALYSIS_MINUTES` (30) in total. The server then
places the boundary at the silence measured in the audio between the last words before and the first
words of the show, so the timestamp is exact rather than rounded to a sentence. Nothing beyond the
analysed parts is ever uploaded or billed.

**Any device, any format.** Send `multipart/form-data` with a `file` field, or the raw bytes as the
request body. Containers and codecs are detected from the content (MP4, MOV, MKV, WebM, AVI, MP3,
M4A, AAC, WAV, FLAC, OGG/Opus, AMR, 3GP, CAF, WMA ...), not from the filename.

**Long uploads.** Add `?stream=true` to receive progress events as NDJSON while processing; the
connection stays active, which proxies with idle timeouts require. Identical uploads are cached by
their SHA-256 (`id`), so retrying after a dropped connection costs nothing; a finished result can also
be fetched with `GET /v1/program-start/{id}`.

**What it costs.** Every result carries `cost`: what this request's provider calls cost at the
published list prices (ElevenLabs per audio hour, Claude per token, from the usage the providers
report) and what the file has cost in total. `POST /v1/spending` gives the totals for the server,
per service, purpose, model and recording; `POST /v1/spending/media` lists every provider request
behind one recording. The records persist in the data directory.

**Authentication.** When the server sets `API_KEYS`, send a key as `X-API-Key: <key>` or
`Authorization: Bearer <key>`.
"""

ERRORS = {
    400: {"description": "Empty or malformed upload"},
    401: {"description": "Missing or invalid API key"},
    413: {"description": "File larger than MAX_UPLOAD_MB"},
    415: {"description": "Not a supported audio/video format"},
    422: {"description": "The file has no decodable audio track"},
    502: {"description": "ElevenLabs or Claude failed; the detail says which and why"},
    503: {"description": "ELEVENLABS_API_KEY or ANTHROPIC_API_KEY is not configured on the server"},
    504: {"description": "The transcription provider timed out"},
}

UPLOAD_BODY = {"requestBody": {"required": True, "content": {
    "multipart/form-data": {"schema": {
        "type": "object", "required": ["file"],
        "properties": {"file": {"type": "string", "format": "binary",
                                "description": "Audio or video recording of a TV broadcast"}}}},
    "application/octet-stream": {"schema": {"type": "string", "format": "binary",
                                            "description": "Raw file bytes; optionally name it with an X-Filename header"}},
}}}

NDJSON_EXAMPLE = "\n".join(json.dumps(line, ensure_ascii=False) for line in (
    {"event": "accepted", "id": "9f2c…", "filename": "recording.mp4", "size_bytes": 1482110330},
    {"event": "progress", "stage": "extracting", "elapsed_seconds": 0.4},
    {"event": "progress", "stage": "transcribing", "pass": 1, "from_seconds": 1200.0, "to_seconds": 2100.0,
     "direction": "after", "anchor_seconds": 1200.0, "elapsed_seconds": 3.1},
    {"event": "progress", "stage": "detecting", "pass": 1, "from_seconds": 1200.0, "to_seconds": 2100.0,
     "elapsed_seconds": 41.0},
    {"event": "result", "result": {"id": "9f2c…", "anchor_seconds": 1200.0, "analyzed_seconds": 900.0, "passes": 1,
                                   "program_start": {"found": True, "status": "found", "seconds": 1277.27,
                                                     "timestamp": "00:21:17.270", "title": "Игри на волята",
                                                     "keywords": ["реалити", "оцеляване", "Арена", "Павел Николов"]}}},
))


# ----- response models ---------------------------------------------------------
class ProgramStart(BaseModel):
    found: bool = Field(description="True when the show begins within the analysed part.")
    status: Literal["found", "already_running", "not_started", "no_speech"] = Field(
        description="`found`: the start is in the analysed part. `already_running`: the show was already under way "
                    "at `analyzed_from_seconds`, so it started earlier. `not_started`: no show begins by "
                    "`analyzed_to_seconds`. `no_speech`: nothing to read.")
    seconds: float | None = Field(description="When the show starts, in seconds from the start of the recording: "
                                              "the middle of the longest silence measured between the last words "
                                              "before it and its first line (0 when the recording opens with it).",
                                  examples=[77.27])
    timestamp: str | None = Field(description="The same moment as `HH:MM:SS.mmm`.", examples=["00:01:17.270"])
    title: str = Field(description="The show's name when it is said in the first minutes; otherwise empty.",
                       examples=["Игри на волята"])
    keywords: list[str] = Field(description="Three to eight short keywords describing the show: format, topic, "
                                            "hosts or participants.", examples=[["реалити", "оцеляване", "Арена"]])


class Detection(BaseModel):
    status: Literal["complete", "skipped"] = Field(
        description="`complete`: Claude read the transcript. `skipped`: no speech in the analysed part, nothing to read.")
    model: str | None = None


class TranscriptInfo(BaseModel):
    language: str | None = Field(description="The language Scribe transcribed.")
    utterances: int
    sounds: int = Field(description="Tagged sounds such as music or applause.")
    speech_seconds: float


class CostTotals(BaseModel):
    usd: float = Field(description="At the providers' published list prices (see `POST /v1/spending`).")
    services: dict[str, float] = Field(description="The same amount split by provider: `elevenlabs`, `anthropic`.")
    requests: int = Field(description="Provider requests behind this amount.")


class Cost(BaseModel):
    currency: Literal["USD"] = "USD"
    request: CostTotals = Field(description="The provider requests this HTTP request caused; all zero when "
                                            "everything came from the cache.")
    media: CostTotals = Field(description="Everything ever spent on this file, retries included.")


class AnalysisResult(BaseModel):
    id: str = Field(description="SHA-256 of the uploaded bytes; use with `GET /v1/program-start/{id}`.")
    job: str | None = Field(description="Names the provider requests this request caused in the spending records "
                                        "(`POST /v1/spending/media`, `jobs` in `POST /v1/spending`); null when "
                                        "everything came from the cache and nothing was spent.")
    filename: str
    media_type: Literal["audio", "video"]
    duration_seconds: float | None = Field(description="The recording's real length, measured by decoding its audio.")
    anchor_seconds: float = Field(description="When the show was announced to start: the middle of the recording, "
                                              "or the `anchor` given with the request.")
    analyzed_from_seconds: float | None = Field(description="Start of the analysed part of the recording.")
    analyzed_to_seconds: float | None = Field(description="End of the analysed part of the recording.")
    analyzed_seconds: float = Field(description="How much of the recording was transcribed and read: the step after "
                                                "the anchor when the show starts in it, the step before it too "
                                                "when needed.")
    analysis_limit_seconds: int = Field(description="The most that is ever analysed (`ANALYSIS_MINUTES`).")
    analysis_step_seconds: int = Field(description="The length of one transcription step (`ANALYSIS_STEP_MINUTES`).")
    passes: int = Field(description="How many steps were transcribed and read.")
    program_start: ProgramStart
    detection: Detection
    transcript: TranscriptInfo
    cached: bool = Field(description="True when the whole result came from an identical earlier upload "
                                     "(no provider cost).")
    cost: Cost = Field(description="What the provider requests cost, for this request and for this file.")
    timings_ms: dict[str, int] = Field(description="Server-side duration of each stage in milliseconds.")


class Processing(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str
    status: Literal["processing"]
    stage: str = Field(description="queued, probing, extracting, transcribing or detecting; the last two carry "
                                   "`pass`, `from_seconds` and `to_seconds` (transcribing also `direction`: "
                                   "`after` or `before` the anchor)")
    elapsed_seconds: float


class Health(BaseModel):
    status: Literal["ok", "degraded"]
    version: str
    transcription_configured: bool
    anthropic_configured: bool
    ffmpeg_available: bool
    auth_required: bool
    model: str = Field(description="The Claude model that reads the transcripts.")
    effort: str = Field(description="How much Claude may think per request (`ANTHROPIC_EFFORT`).")
    analysis_minutes: int
    analysis_step_minutes: int
    limits: dict[str, int]


class Usage(BaseModel):
    cap_usd: float
    charged_usd: float
    reserved_usd: float
    remaining_usd: float
    currency: str


class SpendingQuery(BaseModel):
    since: datetime | None = Field(None, description="Count only provider requests at or after this moment "
                                                     "(ISO 8601; UTC when no offset is given).")
    until: datetime | None = Field(None, description="Count only provider requests at or before this moment.")
    media_id: str | None = Field(None, pattern=SHA256, description="Count only one recording (its `id`).")
    limit: int = Field(100, ge=1, le=1000, description="How many recordings to list in `media` "
                                                       "(most recently used first).")


class Bucket(BaseModel):
    model_config = ConfigDict(extra="allow")
    usd: float
    requests: int


class SpendingEntry(BaseModel):
    filename: str | None
    duration_seconds: float | None
    usd: float = Field(description="Everything spent in this group.")
    services: dict[str, float] = Field(description="Split by provider: `elevenlabs`, `anthropic`.")
    purposes: dict[str, float] = Field(description="Split by purpose: `transcription`, `detection`.")
    purpose_requests: dict[str, int] = Field(description="Provider requests per purpose: how many transcription "
                                                         "steps and Claude passes were paid for.")
    requests: int
    unpriced_requests: int = Field(description="Requests whose model or tier is not in the price list "
                                               "(recorded with their usage, counted as $0).")
    audio_seconds: float = Field(description="Audio sent to ElevenLabs.")
    prompt_tokens: int = Field(description="Tokens sent to Claude (including cached ones).")
    output_tokens: int = Field(description="Tokens Claude produced, its thinking included.")
    first_at: str
    last_at: str


class MediaSpending(SpendingEntry):
    id: str = Field(description="The recording's `id` (SHA-256 of the file).")


class JobSpending(SpendingEntry):
    job: str = Field(description="One analysis run of a recording (the result's `job`). Records written before "
                                 "runs were identified are grouped per recording as `legacy:<id>`.")
    media_id: str


class Spending(BaseModel):
    currency: Literal["USD"]
    total_usd: float = Field(description="Every provider request at the published list prices.")
    requests: int
    unpriced_requests: int
    unrecorded_requests: int = Field(description="Requests since the server started that could not be written "
                                                 "to the records (disk error); their cost is unknown.")
    unreadable_lines: int = Field(description="Damaged lines in the records file that were skipped.")
    media_count: int
    job_count: int
    services: dict[str, Bucket] = Field(description="`elevenlabs` (with `audio_seconds`) and `anthropic` "
                                                    "(with the token counts).")
    purposes: dict[str, Bucket] = Field(description="`transcription`, `detection`.")
    models: dict[str, Bucket]
    media: list[MediaSpending] = Field(description="Per recording, most recently used first.")
    jobs: list[JobSpending] = Field(description="Per analysis run, most recent first; the requests of one job "
                                               "are listed by `POST /v1/spending/media`.")
    first_at: str | None
    last_at: str | None
    pricing: dict = Field(description="The rates applied: USD per audio hour and per million tokens.")
    filters: dict


class MediaSpendingQuery(BaseModel):
    id: str = Field(pattern=SHA256, description="The recording's `id` (SHA-256 of the file).")


class MediaSpendingDetail(MediaSpending):
    jobs: list[JobSpending] = Field(description="One entry per analysis run of this recording, most recent first.")
    records: list[dict] = Field(description="Every provider request for this recording, in order, with its "
                                            "`job`, `detail` (the transcription `step` and its seconds, or the "
                                            "Claude `pass`), usage, the rates applied and `cost_usd`.")


def _auth_dependency(settings: Settings):
    if not settings.auth_required:
        async def open_access():
            return None
        return open_access
    header = APIKeyHeader(name="X-API-Key", auto_error=False, scheme_name="ApiKey")
    bearer = HTTPBearer(auto_error=False, scheme_name="Bearer")
    keys = [key.encode("utf-8") for key in settings.api_keys]

    async def require_api_key(api_key: str | None = Security(header),
                              credentials: HTTPAuthorizationCredentials | None = Security(bearer)):
        supplied = (api_key or (credentials.credentials if credentials else "")).encode("utf-8")
        valid = False
        for key in keys:  # compare against every key: timing reveals nothing
            valid |= secrets.compare_digest(supplied, key)
        if not valid:
            raise HTTPException(401, "A valid API key is required (X-API-Key header or Authorization: Bearer).",
                                headers={"WWW-Authenticate": "Bearer"})
    return require_api_key


def create_app(settings: Settings | None = None, *, transcriber=None, detector=None,
               costs: CostTracker | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    transcriber = transcriber or Transcriber(settings)
    detector = detector or ProgramStartDetector(settings, costs=costs)
    # One record of provider spending, shared by every stage.
    costs = costs or detector.costs
    detector.costs = costs
    service = AnalysisService(settings, transcriber, detector, costs)
    auth = Security(_auth_dependency(settings))

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        _remove_stale_uploads(settings.data_dir / "tmp")
        service.cache.sweep()
        _log_startup_warnings(settings)
        yield
        for client in (transcriber, detector):
            if hasattr(client, "aclose"):
                await client.aclose()

    app = FastAPI(title="Programme Start API", version=__version__, description=DESCRIPTION,
                  lifespan=lifespan, openapi_tags=[
                      {"name": "Analysis", "description": "Where the programme starts"},
                      {"name": "Service", "description": "Health, spending and the Claude spending cap"}])
    app.state.settings, app.state.service = settings, service
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6,
                       exclude_content_types=("application/x-ndjson", "text/event-stream"))
    app.add_middleware(CORSMiddleware, allow_origins=list(settings.cors_origins),
                       allow_methods=["GET", "POST", "OPTIONS"],
                       allow_headers=["Authorization", "X-API-Key", "Content-Type", "X-Filename"])

    @app.exception_handler(Exception)
    async def unexpected_error(_request: Request, _exc: Exception):
        return JSONResponse({"detail": "Internal server error."}, status_code=500)

    @app.post("/v1/program-start", tags=["Analysis"], dependencies=[auth], response_model=AnalysisResult,
              summary="Find when the programme starts in a recording",
              openapi_extra=UPLOAD_BODY,
              responses={**ERRORS, 200: {"description": "JSON with the programme start, or an NDJSON event "
                                                        "stream when `stream=true`.",
                                         "content": {"application/x-ndjson": {"example": NDJSON_EXAMPLE}}}})
    async def find_program_start(
        request: Request,
        stream: bool = Query(False, description="Stream NDJSON progress events, ending with a `result` "
                                                "or `error` event. Recommended for uploads over ~100 MB."),
        anchor: float | None = Query(None, ge=0, description="When the show was announced to start, in seconds "
                                                             "from the start of the recording. Default: the middle "
                                                             "of the recording."),
    ):
        """Transcribes the recording around the announced start, step by step, and asks Claude where the show begins.

        The 15 minutes after the anchor come first; the 15 minutes before it are added only when the
        show is already under way there or has not started. The result's `program_start` carries the
        moment in seconds and as `HH:MM:SS.mmm`, the show's name and a few keywords; when `found` is
        false, `status` says whether the show was already running at `analyzed_from_seconds` or had
        not started by `analyzed_to_seconds`. `analyzed_seconds` and `passes` say how much was needed.

        If Claude fails, the request answers 502; the paid transcription is kept, so uploading the
        same file again only repeats the Claude request.
        """
        if not settings.transcription_configured:
            raise HTTPException(503, "Transcription is not configured: set ELEVENLABS_API_KEY on the server.")
        if not detector.available:
            raise HTTPException(503, "Show start detection is not configured: set ANTHROPIC_API_KEY on the server.")
        directory = settings.data_dir / "tmp" / uuid.uuid4().hex
        try:
            upload = await receive_upload(request, directory, settings.max_upload_bytes)
        except BaseException:
            shutil.rmtree(directory, ignore_errors=True)
            raise
        job = service.submit(upload, anchor)
        if stream:
            return StreamingResponse(_events(job, upload), media_type="application/x-ndjson",
                                     headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        try:
            # Shielded: if the client goes away the work still finishes and is cached.
            result = await asyncio.shield(job.task)
        except PipelineError as exc:
            raise HTTPException(exc.status, exc.detail) from None
        # A request that joined someone else's identical upload gets its own filename back.
        return {**result, "filename": upload.filename}

    @app.get("/v1/program-start/{id}", tags=["Analysis"], dependencies=[auth], response_model=AnalysisResult,
             summary="Fetch a result by id",
             responses={202: {"model": Processing, "description": "Still processing"},
                        404: {"description": "Unknown or expired id"}})
    async def get_program_start(id: str = Path(pattern=SHA256, description="The `id` (SHA-256 of the file)")):
        """Returns a finished result (kept for `CACHE_TTL_HOURS`), or 202 while it is processing."""
        entry, progress = service.status(id)
        finished = entry is not None and entry.get("detection") is not None
        if progress and not finished:
            return JSONResponse({"id": id, "status": "processing", **progress}, status_code=202)
        if not finished:
            raise HTTPException(404, "No result for this id. It may have expired; upload the file again.")
        cost = await asyncio.to_thread(costs.cost_of, id)
        return build_result(entry, True, {}, cost=cost)

    @app.post("/v1/spending", tags=["Service"], dependencies=[auth], response_model=Spending,
              summary="What the provider requests have cost")
    async def spending(query: SpendingQuery | None = None):
        """Totals for this server at the published list prices: overall, per service (ElevenLabs,
        Anthropic), per purpose (transcription, detection), per model, per recording and per job
        (one analysis run, with how many transcription steps and Claude passes it paid for).

        Every ElevenLabs and Claude request is priced from the usage the provider reported (audio
        seconds; input, cached and output tokens) and stored in the data directory, so the totals
        survive restarts. The body is optional; use it to narrow the period or pick one recording.
        """
        query = query or SpendingQuery()
        return await asyncio.to_thread(costs.summary, query.since, query.until, query.media_id, query.limit)

    @app.get("/v1/spending/{id}", tags=["Service"], dependencies=[auth], response_model=MediaSpendingDetail,
             summary="What one recording cost, by its id",
             responses={404: {"description": "No provider request was recorded for this id"}})
    async def spending_by_id(id: str = Path(pattern=SHA256, description="The recording's `id` (SHA-256 of the file)")):
        """Everything spent on one recording: the totals per service and purpose, one entry per job
        (analysis run) with the steps and passes it paid for, and every provider request with its
        step or pass, usage, rates and amount."""
        found = await asyncio.to_thread(costs.media, id)
        if found is None:
            raise HTTPException(404, "No spending is recorded for this id.")
        return found

    @app.post("/v1/spending/media", tags=["Service"], dependencies=[auth], response_model=MediaSpendingDetail,
              summary="What one recording cost (POST form of GET /v1/spending/{id})",
              responses={404: {"description": "No provider request was recorded for this id"}})
    async def media_spending(query: MediaSpendingQuery):
        """The same as `GET /v1/spending/{id}`, with the `id` in a JSON body."""
        found = await asyncio.to_thread(costs.media, query.id)
        if found is None:
            raise HTTPException(404, "No spending is recorded for this id.")
        return found

    @app.get("/v1/usage", tags=["Service"], dependencies=[auth], response_model=Usage,
             summary="Claude spending against the lifetime cap")
    async def usage():
        return await asyncio.to_thread(detector.budget_status)

    @app.get("/health", tags=["Service"], response_model=Health, summary="Readiness and configuration")
    async def health():
        ffmpeg = media.available()
        ready = ffmpeg and settings.transcription_configured and settings.anthropic_configured
        return {"status": "ok" if ready else "degraded",
                "version": __version__,
                "transcription_configured": settings.transcription_configured,
                "anthropic_configured": settings.anthropic_configured,
                "ffmpeg_available": ffmpeg, "auth_required": settings.auth_required,
                "model": detector.model, "effort": detector.effort, "analysis_minutes": settings.analysis_minutes,
                "analysis_step_minutes": service.step // 60,
                "limits": {"max_upload_mb": settings.max_upload_mb,
                           "max_concurrent_jobs": settings.max_concurrent_jobs}}

    index = settings.frontend_dir / "index.html"

    @app.get("/", include_in_schema=False)
    async def home():
        if settings.web_ui and index.is_file():
            # Never reused from a browser cache (not even the back/forward cache): the page is
            # one small file and changes with every deploy.
            return FileResponse(index, headers={"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache"})
        return RedirectResponse("/docs")

    return app


def _remove_stale_uploads(directory, max_age_hours: float = 3):
    """Delete upload folders left behind by a crash. Recent ones may belong to
    another process sharing this data directory, so only old ones are removed."""
    if not directory.is_dir():
        return
    cutoff = time.time() - max_age_hours * 3600
    for path in directory.iterdir():
        try:
            if path.stat().st_mtime >= cutoff:
                continue
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink()
        except OSError:
            pass


async def _events(job: Job, upload: Upload):
    def line(payload: dict) -> bytes:
        return (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")

    def elapsed() -> float:
        return round(time.monotonic() - job.started, 1)

    queue = job.listen()
    try:
        yield line({"event": "accepted", "id": upload.sha256, "filename": upload.filename,
                    "size_bytes": upload.size})
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=HEARTBEAT_SECONDS)
            except asyncio.TimeoutError:
                event = job.last  # heartbeat: keeps proxies from closing an idle connection
            if event is None:
                break
            yield line({"event": "progress", **event, "elapsed_seconds": elapsed()})
        try:
            yield line({"event": "result", "result": {**job.task.result(), "filename": upload.filename}})
        except PipelineError as exc:
            yield line({"event": "error", "status": exc.status, "detail": exc.detail})
        except Exception:
            yield line({"event": "error", "status": 500, "detail": "Internal server error."})
    finally:
        job.listeners.discard(queue)


def _log_startup_warnings(settings: Settings):
    import os
    if not settings.auth_required:
        log.warning("API_KEYS is not set: anyone who can reach this server can spend your provider credits.")
    if not settings.transcription_configured:
        log.warning("ELEVENLABS_API_KEY is not set: /v1/program-start will answer 503.")
    if not settings.anthropic_configured:
        log.warning("ANTHROPIC_API_KEY is not set: /v1/program-start will answer 503.")
    if not media.available():
        log.warning("FFmpeg/FFprobe not found on PATH.")
    if os.getenv("RAILWAY_ENVIRONMENT") and not os.getenv("RAILWAY_VOLUME_MOUNT_PATH"):
        log.warning("No Railway volume attached: the Claude spending ledger, the spending records "
                    "and the result cache reset on every deploy. Attach a volume (mount path /data).")
