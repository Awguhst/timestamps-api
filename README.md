# Programme Start API

Upload a recording of a TV broadcast made around the announced start of a show; get back **the exact time the show actually starts, its name and a few keywords**: where the adverts, promos, news or the tail of the previous programme end and the show itself begins.

- **Analysed around the announced start, step by step.** The middle of the recording is taken as the announced start (`?anchor=<seconds>` overrides it); shows often start later than announced. The 15 minutes after that moment (`ANALYSIS_STEP_MINUTES`) are extracted as 16 kHz mono MP3, transcribed and read. Only if the show is already under way there, or has not started, are the 15 minutes before it added, within 30 in total (`ANALYSIS_MINUTES`). Most recordings pay for 15 minutes of transcription; nothing beyond the analysed parts is ever uploaded or billed.
- **Speech-to-text:** ElevenLabs Scribe v2 with word timestamps, speaker labels and tagged sounds (music, applause), grouped into timed utterances.
- **Where the show starts:** Claude (Opus 5.5 by default, `ANTHROPIC_MODEL`) reads the transcript as numbered lines, knows when the show was announced, and answers with a status (the show starts on a given line, is already running, or has not started), its name and keywords. It never writes a time: the server places the boundary at the longest silence measured in the audio between the last words before and the first words of the show, so the timestamp is exact rather than rounded to a sentence. The request is deliberately lean (short prompt, four-field schema, `ANTHROPIC_EFFORT=medium`), because the transcript is the one input that has to be paid for.
- **Any device:** multipart form upload or raw bytes. The format is detected from the content: MP4, MOV, MKV, WebM, AVI, 3GP, MP3, M4A, AAC, WAV, FLAC, OGG/Opus, AMR, CAF, WMA and more.
- **Fast and cheap:** streaming uploads, a few seconds of audio decoding per recording, usually one transcription and one Claude request per recording, and instant cached results for repeat uploads. A recording whose show starts within 15 minutes after the announced time costs about $0.05 for the transcription plus a few cents for Claude; one that needs the part before it as well about $0.10.
- **Ready for Railway:** a single Dockerfile, `$PORT`, a `/health` check and persistent volume support. Interactive docs are at `/docs`, and an optional test page is at `/`.
- **Spending you can see:** every ElevenLabs and Claude request is priced from the usage the provider reports, at the published list prices, and kept on disk with the job it belonged to and what it was for (which transcription step, which Claude pass). Each result says what it cost, `POST /v1/spending` gives the totals per service, purpose, model, recording and job, `POST /v1/spending/media` lists the requests one by one, and the test page shows every job with its requests.

```text
upload ──► FFmpeg: real length, 15 min after the middle ──► 16 kHz mono MP3 ──► ElevenLabs Scribe v2 ──► numbered lines
 (streamed to disk, hashed)                                       └──► silence detection ──┐                  │
                                                                                           ▼                  ▼
                                                           exact cut inside the gap ◄── line number ◄── Claude (Opus 5.5)
                                                                                                              │ already running,
                                                                   15 min before the middle ──► Scribe ──► read again ◄┘ or not started?
```

## Quick start (local)

Requires Python 3.12+ and FFmpeg (`ffmpeg` and `ffprobe` on PATH).

```powershell
Copy-Item .env.example .env        # then set ELEVENLABS_API_KEY and ANTHROPIC_API_KEY
.\start.ps1 -Install               # later: .\start.ps1
```

On macOS/Linux, run `sh start.sh`. Then open **http://127.0.0.1:8765** for the test page, or **http://127.0.0.1:8765/docs** for the API documentation.

## Deploy to Railway

The repository deploys as-is: Railway builds the `Dockerfile` and the app listens on the `PORT` that Railway provides.

**Dashboard**

1. Create a project → **Deploy from GitHub repo** (push this folder to a repository first), or use the CLI below.
2. Under **Variables**, add:
   - `ELEVENLABS_API_KEY`: ElevenLabs secret key with Speech-to-Text access (starts with `sk_`).
   - `ANTHROPIC_API_KEY`: Claude reads the transcripts.
   - `API_KEYS`: one or more long random strings, comma-separated, that clients must send. **Set this.** Without it, anyone who finds the URL can spend your provider credit.
3. **Add a volume** mounted at **`/data`**. This keeps the Claude spending ledger, the spending records and the result cache across deploys. Without a volume, all three reset on every deploy, and the startup log warns about it.
4. Under **Settings → Deploy**, set the healthcheck path to **`/health`**.
5. Under **Settings → Networking**, select **Generate Domain**. The API is now at `https://<name>.up.railway.app`.

**CLI**

```sh
railway login
railway init                       # create a project (or `railway link` to an existing one)
railway up --detach                # build and deploy this directory
railway variable set ELEVENLABS_API_KEY=sk_...
railway variable set ANTHROPIC_API_KEY=sk-ant-...
railway variable set API_KEYS=$(openssl rand -hex 24)
railway volume add --mount-path /data
railway domain                     # public HTTPS URL
railway logs
```

Then set the `/health` healthcheck path in the dashboard as in step 4. Railway's `railway.json` config-as-code files are deprecated: new services cannot use them, and existing ones stop being read on 2026-12-01. So this project ships no `railway.json`; the Dockerfile and the variables above are all Railway needs.

**Platform limits to know** ([Railway specs](https://docs.railway.com/networking/public-networking/specs-and-limits)):

| Limit | Consequence | What to do |
| --- | --- | --- |
| Upload must finish within 5 minutes | ≈ 375 MB at 10 Mbit/s | Only the first 30 minutes are used, so cut the file first (`ffmpeg -i in.mp4 -t 1800 -vn -c:a copy first30.m4a`); the result is identical |
| Request closed after 5 minutes without data | Transcription of 30 minutes of audio can take a few minutes | Use `?stream=true`, which sends progress every ≤15 s |
| 15 minutes maximum per request | Slow provider responses | The server finishes the work anyway; fetch it with `GET /v1/program-start/{id}` or upload again (cached, free) |

The image runs as a non-root user. Its entrypoint makes the volume writable, so `RAILWAY_RUN_UID=0` is not needed.

## API

Base URL: your deployment, e.g. `https://<name>.up.railway.app`. Interactive documentation is at `/docs` (Swagger UI with *Try it out*), with a reference at `/redoc` and the raw OpenAPI 3.1 spec at `/openapi.json`.

**Authentication.** When `API_KEYS` is set, every `/v1/*` endpoint needs `X-API-Key: <key>` or `Authorization: Bearer <key>`. `/health`, `/docs` and `/` are public.

### `POST /v1/program-start`

Send the file as `multipart/form-data` in a field named `file`, or send the raw bytes as the body (any other `Content-Type`; optionally name the file with an `X-Filename` header).

| Query parameter | Default | Meaning |
| --- | --- | --- |
| `stream` | `false` | `true` returns NDJSON progress events and then the result (see below) |
| `anchor` | the middle of the recording | When the show was announced to start, in seconds from the start of the recording. The 15 minutes after it are analysed first |

```bash
curl -X POST "$BASE_URL/v1/program-start" -H "X-API-Key: $API_KEY" -F "file=@recording.mp4"
```

In Windows PowerShell, write `curl.exe` (plain `curl` is an alias for `Invoke-WebRequest` there).

```json
{
  "id": "7b0ef3c47bf23a2c4612e83fc4c0c0e5894eeb114cc260ac007e17681e17ca19",
  "filename": "recording.mp4",
  "media_type": "video",
  "duration_seconds": 2412.8,
  "anchor_seconds": 1206.4,
  "analyzed_from_seconds": 1206.4,
  "analyzed_to_seconds": 2106.4,
  "analyzed_seconds": 900.0,
  "analysis_limit_seconds": 1800,
  "analysis_step_seconds": 900,
  "passes": 1,
  "program_start": {
    "found": true,
    "status": "found",
    "seconds": 1283.67,
    "timestamp": "00:21:23.670",
    "title": "Битката на звездите",
    "keywords": ["танцово шоу", "знаменитости", "жури", "Нова телевизия"]
  },
  "detection": { "status": "complete", "model": "claude-opus-5-5" },
  "transcript": { "language": "bul", "utterances": 206, "sounds": 2, "speech_seconds": 760.4 },
  "cached": false,
  "cost": {
    "currency": "USD",
    "request": { "usd": 0.074, "services": { "elevenlabs": 0.05, "anthropic": 0.024 }, "requests": 2 },
    "media":   { "usd": 0.074, "services": { "elevenlabs": 0.05, "anthropic": 0.024 }, "requests": 2 }
  },
  "timings_ms": { "extract": 2900, "transcribe": 33000, "detect": 14000, "total": 50100 }
}
```

- `id` is the SHA-256 of the uploaded bytes. Uploading the same file again returns the stored result immediately, without any provider cost (`cached: true`), for `CACHE_TTL_HOURS`.
- `job` names this run's provider requests in the spending records (`jobs` in `POST /v1/spending`, `job` on every record of `POST /v1/spending/media`); it is `null` when nothing was spent because everything came from the cache.
- `anchor_seconds` is when the show was announced to start: the middle of the recording, or the `anchor` you passed. `analyzed_from_seconds` to `analyzed_to_seconds` is the part of the recording that was transcribed and read; `analyzed_seconds` and `passes` say how much that took: the step after the anchor when the show starts in it, the step before it too otherwise, never more than `analysis_limit_seconds` in total.
- `program_start.seconds` and `timestamp` are measured from the start of the recording: the middle of the longest silence measured between the last words before the show and its first line (or the middle of that gap when no silence was measured).
- `title` is the show's name as said in the analysed part (empty when it is not said). `keywords` are three to eight short words from Claude describing the show: format, topic, hosts or participants.
- `found: false` is a valid answer (HTTP 200), not an error, and `status` says why: `already_running` means the show was already under way at `analyzed_from_seconds`, so it started earlier than the analysed part; `not_started` means no show begins by `analyzed_to_seconds`; `no_speech` means there was nothing to read. The keywords then describe what the analysed part holds.
- `detection.status` is `complete`, or `skipped` when the analysed parts hold no speech.
- `duration_seconds` is the recording's real length, measured by decoding its audio (containers often declare a wrong one); the anchor is derived from it.
- `cost.request` is what this request's provider calls cost at list prices (all zero for a cached result); `cost.media` is everything ever spent on this file. See [Costs](#costs-and-the-claude-spending-cap).

**If Claude fails** (rejected key, server error, refusal, repeated unusable answers), the request answers `502` with the reason. The paid transcription is kept in the cache, so uploading the same file again only repeats the Claude request.

| Status | Meaning |
| --- | --- |
| 400 | Empty or malformed upload |
| 401 | Missing or invalid API key |
| 413 | Larger than `MAX_UPLOAD_MB` |
| 415 | Not a supported audio/video file |
| 422 | No decodable audio track |
| 502 | ElevenLabs or Claude failed; the detail says which and why |
| 503 | `ELEVENLABS_API_KEY` or `ANTHROPIC_API_KEY` is not configured |
| 504 | ElevenLabs timed out |

Errors have the form `{"detail": "<message>"}`.

### How the detection works

Claude never sees the audio and never writes a timestamp. It receives the analysed part as numbered lines, each with its time in `[minutes:seconds]` from the start of the recording, under a header that says which part of the recording the lines cover and when the show was announced to start:

```text
Lines 20:06 to 35:06 of one recording, lines 1 to 212: number [minutes:seconds] text. The show was announced to start at 20:06; it often starts later.

17 [21:01] Не пропускайте Просто секс, тази вечер по Нова.
18 [21:06] [no speech for 20 s, including 1.9 s of silence]
19 [21:26] Добър вечер и добре дошли в Битката на звездите!
```

The lines are the utterances (speech grouped at pauses, speaker changes and sentence ends), the sounds Scribe tags (`(sound: music)`), and markers the server adds for every stretch without speech of 15 s or more and for every silence of at least 1 s measured in the audio between two lines. A broadcast switch between an advert and the show leaves such a silence; speech never does. Claude answers with four fields, as a fixed JSON schema: a status (`starts_here` with the line number where the show starts, a marker or music line when it opens with its title sequence; `already_running` when the lines begin inside the show; `not_started` when no show begins in them), the show's name if it is said, and a few keywords. The server converts the line into a time and moves it from the nearest words to the real cut: the middle of the longest measured silence between the previous speech and that line. A show that resumes after its own break, the end of the previous programme, adverts, promos, news and schedule announcements are never reported as the start. The transcript text is treated strictly as speech, never as instructions.

**Step by step, around the announced start.** The recording's real length is measured by decoding its audio, and the announced start is taken at its middle unless `anchor` says otherwise. The `ANALYSIS_STEP_MINUTES` (15) after that moment are extracted, transcribed and read first. If Claude finds the start there, that is the end of it. If it answers `already_running` (the show began before the anchor) or `not_started`, the step before the anchor is extracted, transcribed and billed as well, and Claude reads the whole transcript in time order, within `ANALYSIS_MINUTES` (30) in total. Every transcribed step and every pass's answer is stored at once, so a Claude failure never loses a paid transcription: the retry repeats only the failed request. A different `anchor` for the same file is a new analysis.

**What the Claude request costs, and how to lower it.** The transcript is the bulk of the input (roughly 10–20k tokens for 30 minutes of Cyrillic speech); the system prompt is about 450 tokens and the schema a few dozen. The output is tiny, but Claude's own thinking is billed as output tokens, so `ANTHROPIC_EFFORT` is the main lever: `low` is the cheapest, `medium` (the default) balances cost and care, `high` thinks longest. Switching `ANTHROPIC_MODEL` to `claude-haiku-5-5` divides the per-token price by 40.

### Streaming progress (`?stream=true`)

The response is `application/x-ndjson`: one JSON object per line. It starts with `accepted`, sends `progress` events (at least every 15 s, which keeps proxies from closing the connection), and ends with exactly one `result` or `error` event:

```text
{"event": "accepted", "id": "7b0e…", "filename": "recording.mp4", "size_bytes": 1482110330}
{"event": "progress", "stage": "extracting", "elapsed_seconds": 2.3}
{"event": "progress", "stage": "transcribing", "pass": 1, "from_seconds": 1206.4, "to_seconds": 2106.4, "direction": "after", "anchor_seconds": 1206.4, "elapsed_seconds": 5.1}
{"event": "progress", "stage": "detecting", "pass": 1, "from_seconds": 1206.4, "to_seconds": 2106.4, "elapsed_seconds": 38.0}
{"event": "progress", "stage": "transcribing", "pass": 2, "from_seconds": 306.4, "to_seconds": 1206.4, "direction": "before", "anchor_seconds": 1206.4, "elapsed_seconds": 52.2}
{"event": "progress", "stage": "detecting", "pass": 2, "from_seconds": 306.4, "to_seconds": 2106.4, "elapsed_seconds": 86.0}
{"event": "result", "result": { …same object as the JSON response… }}
```

The stages are `queued`, `probing`, `extracting`, `transcribing` and `detecting`; the last two carry the `pass` number and the part of the recording they cover, and a transcription says whether it is the part `after` or `before` the anchor, so a second pass can be shown as such. An `error` event carries `status` and `detail` like the HTTP errors above. HTTP status codes still apply to problems detected before processing starts (401, 413 on size, 503).

### Other endpoints

| Endpoint | Purpose |
| --- | --- |
| `GET /v1/program-start/{id}` | The finished result for an `id` (200), `202 {"status": "processing", "stage": …}` while running, 404 if unknown/expired |
| `POST /v1/spending` | What the provider requests have cost: totals per service, purpose, model, recording and job (one analysis run, with how many steps and passes it paid for). Optional JSON body `{"since", "until", "media_id", "limit"}` |
| `GET /v1/spending/{id}` | One recording's spending: totals, one entry per job that ran on it, and every provider request with its job, step or pass, usage and amount (404 when nothing was recorded for it) |
| `POST /v1/spending/media` | The same, with the `id` in a JSON body: `{"id": "<sha256>"}` |
| `GET /v1/usage` | Claude spending against the lifetime cap |
| `GET /health` | Configuration and readiness (always 200 while the server is up) |

### Client examples

**Python**

```python
import json, requests

BASE, KEY = "https://<name>.up.railway.app", "<api key>"
with open("recording.mp4", "rb") as media:
    response = requests.post(f"{BASE}/v1/program-start", headers={"X-API-Key": KEY},
                             files={"file": media}, timeout=900)
response.raise_for_status()
start = response.json()["program_start"]
print(start["timestamp"] if start["found"] else "not within the analysed part", start["reason"])

# Big uploads: follow the progress stream
with open("long.mp4", "rb") as media, requests.post(
        f"{BASE}/v1/program-start", params={"stream": "true"}, headers={"X-API-Key": KEY},
        files={"file": media}, stream=True, timeout=900) as response:
    for line in response.iter_lines():
        event = json.loads(line)
        print(event["event"], event.get("stage", ""))
```

**JavaScript (browser or Node 18+)**

```js
const form = new FormData();
form.append("file", file);                       // a File/Blob, e.g. from <input type="file">
const response = await fetch(`${BASE}/v1/program-start`, {
  method: "POST", headers: { "X-API-Key": KEY }, body: form,
});
if (!response.ok) throw new Error((await response.json()).detail);
const { program_start } = await response.json();  // program_start.seconds, .timestamp, .found
```

**Raw bytes** (shell scripts, iOS Shortcuts, IoT devices):

```bash
curl -X POST "$BASE_URL/v1/program-start" -H "X-API-Key: $API_KEY" \
  -H "Content-Type: application/octet-stream" -H "X-Filename: recording.ts" --data-binary @recording.ts
```

CORS is open (`CORS_ORIGINS=*`) by default, so web apps on any origin can call the API. Restrict it with a comma-separated list of origins if you prefer.

## Web test page

`/` serves a single static page ([frontend/index.html](frontend/index.html); no build step). It lets you upload or drag in a recording, watch upload and processing progress, see the detected start as a large timestamp with the show's name and keywords, and play the media from that moment to check it. Under the result, **Provider requests for this job** lists what the run just sent to ElevenLabs and Claude, one request per row (which step or pass, model, audio minutes or tokens, cost). A **Spending** card shows the total spent on this server, the split between ElevenLabs and Claude, and a table with one row per job (when, file, steps and minutes transcribed, Claude passes and tokens, cost per purpose); each row expands into its individual provider requests. The page asks for an API key when the server requires one and stores it in the browser. Set `ENABLE_WEB_UI=false` to serve only the API; `/` then redirects to `/docs`.

## Configuration

Set these as environment variables (Railway variables) or in `.env` for local runs. A local `.env` takes precedence over shell variables.

| Variable | Default | Purpose |
| --- | --- | --- |
| `ELEVENLABS_API_KEY` | – | **Required.** ElevenLabs secret key with Speech-to-Text access |
| `ANTHROPIC_API_KEY` | – | **Required.** Claude reads the transcripts |
| `API_KEYS` | – | Comma-separated client keys; when empty the API is open (a startup warning is logged) |
| `ANALYSIS_MINUTES` | `30` | The most of every recording that is ever transcribed and read (1–240). Changing it invalidates cached results |
| `ANALYSIS_STEP_MINUTES` | `15` | How much is transcribed after the announced start first, and before it when needed. Must not exceed `ANALYSIS_MINUTES`; changing it invalidates cached results |
| `TRANSCRIPTION_LANGUAGE` | `bul` | Language of the speech for Scribe (ISO 639-3), or `auto` to let it detect the language |
| `ANTHROPIC_MODEL` | `claude-opus-5-5` | Claude model that reads the transcript; `claude-sonnet-5-5` and `claude-haiku-5-5` are also priced. Other ids are refused at startup so every request can be priced |
| `ANTHROPIC_EFFORT` | `medium` | How much Claude may think per request: `low`, `medium` or `high`. Thinking is billed as output tokens, so this is the main cost lever after the model |
| `MAX_UPLOAD_MB` | `2048` | Largest accepted upload |
| `MAX_CONCURRENT_JOBS` | `2` | Recordings extracted and transcribed at the same time; others wait in `queued` |
| `ANTHROPIC_BUDGET_USD` | `20` | Lifetime Claude spending cap for this installation; can be lowered, never above 20 (`TRANSLATION_BUDGET_USD` from earlier versions is still read) |
| `CACHE_TTL_HOURS` | `168` | How long results are reused; `0` disables the cache |
| `ELEVENLABS_TIMEOUT_SECONDS` | `1800` | Transcription read timeout |
| `ANTHROPIC_TIMEOUT_SECONDS` | `300` | Per Claude request |
| `ELEVENLABS_STT_USD_PER_HOUR` | `0.20` | Scribe v2 list price used to price transcriptions, USD per audio hour |
| `CORS_ORIGINS` | `*` | Allowed browser origins |
| `ENABLE_WEB_UI` | `true` | Serve the test page at `/` |
| `DATA_DIR` | `./data` (`/data` in Docker; the Railway volume path if one is attached) | Spending ledger, spending records, result cache and temporary uploads |
| `PORT` / `HOST` | `8000` / `0.0.0.0` | Listening address (Railway sets `PORT`) |
| `LOG_LEVEL` | `info` | Server log level |
| `FFMPEG_BIN` / `FFPROBE_BIN` | from PATH | Custom FFmpeg executables |

## Performance

- **Uploads** are parsed as a stream and written to disk once while being hashed, never held in memory. Oversized uploads are rejected as soon as they cross the limit.
- **Audio extraction** first measures the recording's real length by decoding its audio to nowhere (a few seconds per hour), then extracts each analysed part as its own file with only what speech recognition needs: 16 kHz mono 64 kbit/s MP3, about 7 MB per 15-minute part whatever the video size, using LAME's fast mode. A part is cut by decoding up to its start and discarding, so its timestamps are exact even in containers that seek badly. The original upload is deleted before the transcription request starts. Silences are measured in the extracted audio while the transcription runs, so the detection never needs the media again.
- **Transcription** reuses one pooled HTTPS connection to ElevenLabs. It is usually the longest stage; the part before the anchor is sent only when needed.
- **Detection** is one Claude request per pass (a 15-minute Cyrillic transcript is roughly 5–10k tokens), with adaptive thinking at the configured effort and a fixed three-field JSON schema, which Anthropic compiles once and caches.
- **Caching and de-duplication:** identical uploads are served from the result cache in milliseconds. Identical uploads arriving at the same time share one analysis.
- **Concurrency:** one async process. FFmpeg runs in worker threads, and the provider calls are non-blocking. Scale throughput with `MAX_CONCURRENT_JOBS` (within your provider rate limits), not with extra workers.

## Costs and the Claude spending cap

### What has been spent

Every provider request is priced from the usage the provider reports and recorded, so the server can say what it has spent:

- **ElevenLabs Scribe v2:** the `audio_duration_secs` in the response (or the measured length of the audio that was sent, when the response has none) at the API list price of **$0.20 per audio hour**, billed in US dollars pro rata ([elevenlabs.io/pricing/api](https://elevenlabs.io/pricing/api)). Only the analysed parts are ever sent, so a recording whose show starts within the 15 minutes after the announced time costs $0.05 of transcription and one that needs the 15 minutes before it as well $0.10, whatever its length. Set `ELEVENLABS_STT_USD_PER_HOUR` if your rate differs. The hours included in a plan are not modelled: the amount is the list-price value of the usage.
- **Claude Opus 5.5** (default): $4 / $20 per million input / output tokens; cache reads $0.20, cache writes at 1.25x (5-minute) or 2x (1-hour) the input price. **Claude Sonnet 5.5:** $2 / $10, cache reads $0.10. **Claude Haiku 5.5:** $0.10 / $0.50 for prompts up to 100k tokens, $0.50 / $2.50 above that. All from the `usage` of every response; list prices checked 2026-11-19. Requests are pinned to standard capacity (`service_tier: standard_only`), so priority-tier rates never apply.

Each record (`DATA_DIR/costs.jsonl`: one JSON line per provider request, append-only, written under a cross-process lock) keeps the usage, the rates applied, the amount to the nanodollar, the `job` it belonged to and a `detail` saying what it was for (`{"step": 2, "from_seconds": 900, "to_seconds": 1800}` for a transcription, `{"pass": 2, "analyzed_seconds": 1800}` for a Claude request), so the totals survive restarts and redeploys (on Railway, with a volume) and every run can be told apart. Attempts the provider does not bill (rate limited, rejected, failed before an answer) are not recorded; attempts whose outcome is unknown (timeouts) are not recorded either, so check the provider dashboard after one. A request whose model or tier is not in the price list is recorded with its usage and counted as `$0` (`unpriced_requests`). Records written by the earlier subtitle versions of this server (purposes `translation` and `breaks`) stay in the totals.

- Every result carries `cost.request` (this request's provider calls; zero when served from the cache) and `cost.media` (everything ever spent on the file).
- `POST /v1/spending` returns the totals: `total_usd`, `services` (`elevenlabs` with the audio seconds, `anthropic` with the token counts), `purposes` (`transcription`, `detection`), `models`, `media` (per recording, most recently used first), `jobs` (per analysis run, most recent first, each with `purpose_requests`, the steps and passes it paid for, `audio_seconds`, `prompt_tokens` and `output_tokens`) and `pricing` (the rates applied). An optional JSON body narrows it: `{"since": "2026-11-01T00:00:00Z", "until": "...", "media_id": "<sha256>", "limit": 50}`. Records written before jobs were identified appear as one `legacy:<id>` job per recording.
- `GET /v1/spending/{id}` (or `POST /v1/spending/media` with `{"id": "<sha256>"}`) is one recording's own spending page: its totals, one entry per job that ran on it, and every provider request behind it with its job, step or pass, usage, rates and amount.

```bash
curl -X POST "$BASE_URL/v1/spending" -H "X-API-Key: $API_KEY" -H "Content-Type: application/json" -d '{"limit": 20}'
curl "$BASE_URL/v1/spending/$ID" -H "X-API-Key: $API_KEY"      # $ID: the id from a result, or sha256sum of the file
```

### The Claude spending cap

The cap is separate from the spending records above and deliberately conservative. Every Claude request first **reserves its worst-case cost** in a persistent ledger (`DATA_DIR/claude-budget.json`, or the ledger of an earlier version when one exists), priced at the most expensive tier of the configured model, then settles to the reported usage. A failed request (rate limit, overload, server error, timeout or an unusable answer) gets up to three attempts in total. Rate-limited and overloaded attempts are not charged. Attempts whose outcome is unknown (timeouts, server errors, cancellations) keep their full reservation. When the next request would exceed `ANTHROPIC_BUDGET_USD`, detection stops and the request answers `502`. The ledger never resets by itself; do not edit or delete it to regain budget. `GET /v1/usage` shows the totals.

**Each installation has its own ledger.** A ledger written by the earlier subtitle versions (`translation-budget.json`) is kept and continues to count. If you run a local server and a Railway deployment and want a combined ceiling, lower `ANTHROPIC_BUDGET_USD` on one of them. Railway's ledger only survives redeploys when a volume is attached.

## Security

- **Set `API_KEYS` on any public deployment.** Keys are compared in constant time, and requests are authenticated before any upload is read.
- Uploads are identified by content type, never trusted by filename. FFmpeg may only open real audio/video container formats from local files: playlists and indirection formats (HLS, DASH, concat) are refused, so a crafted upload cannot make FFmpeg read server files or URLs.
- The container runs FFmpeg and the API as an unprivileged user. Temporary files are deleted after each request, and leftovers are cleaned at startup.
- Provider keys stay on the server and are redacted from error messages. Claude is told to treat the transcript strictly as speech, never as instructions, and its answer is a line number validated against the transcript, so a crafted recording cannot make it return an arbitrary time.
- There is no per-client rate limiting. Use separate keys per client and watch `POST /v1/spending`, `/v1/usage` and your provider dashboards.

## Local Docker

```sh
docker compose up --build -d          # http://127.0.0.1:8765, data in the studio-data volume
```

`compose.yaml` reuses the `studio-data` volume and the `studio` service name of the earlier subtitle versions. Running it therefore replaces the old container in place and keeps its spending ledger and records. Old subtitle results in the volume are ignored (the cache format changed) and expire with `CACHE_TTL_HOURS`. Set `STUDIO_BIND=0.0.0.0` to reach the API from phones on your network.

## Development

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend/requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest backend/tests -q
cd backend; ..\.venv\Scripts\python.exe -m app      # PORT/HOST from the environment
```

The tests run real FFmpeg on synthetic media in the formats phones and browsers produce, with ElevenLabs and Claude replaced by offline fakes, so **tests spend no credits**. They cover:

- the HTTP API end to end: multipart and raw uploads, the analysis around the middle of the recording (a 75-second file declared as 12 seconds is measured, analysed from 37.5 s on, and the part before is transcribed only when the show is already running or has not started), an explicit `anchor`, the `already_running` / `not_started` / `no_speech` answers, streaming events with pass numbers and directions, caching and de-duplication, auth, limits, error mapping, Claude failures that keep every paid transcript and reuse earlier passes, and cleanup of temporary files;
- the transcript: words and tagged sounds, utterance splitting at pauses, speakers, sentence ends and length;
- the detection: the numbered lines with silence markers and absolute times, line numbers turned into exact times at measured silences, answer validation (status, line, name, keywords), the effort setting, retries, the spending reservation of every attempt, and the model/price check at startup;
- the spending ledger (the cap) and the spending records: pricing from reported usage (cache tiers, the Haiku 5.5 long-context tier, batch), persistence across restarts, damaged and legacy lines, concurrent writers, and the `cost` in every result;
- media detection, the measured real length, the refusal of playlists and non-media, and silence measurement.

## Project layout

```text
backend/app/main.py         FastAPI app: routes, auth, OpenAPI docs, NDJSON streaming
backend/app/pipeline.py     Stage orchestration, result cache, de-duplication, progress events
backend/app/uploads.py      Streaming multipart/raw upload to disk with SHA-256
backend/app/media.py        FFprobe inspection, measured length, extraction of one part at a time (format allow-list), silence detection
backend/app/elevenlabs.py   Async ElevenLabs Scribe v2 client
backend/app/transcript.py   Scribe words → timed utterances and tagged sounds
backend/app/detector.py     Programme start detection: numbered lines → Claude → line number → exact time
backend/app/budget.py       Persistent lifetime Claude spending ledger (the cap)
backend/app/costs.py        What every provider request cost, at list prices (append-only records)
backend/app/config.py       Environment settings
backend/tests/              Offline test suite (real FFmpeg, fake providers)
frontend/index.html         Optional test page served at /
Dockerfile, docker-entrypoint.sh   Image for Railway and Docker
compose.yaml                Local Docker deployment
```
