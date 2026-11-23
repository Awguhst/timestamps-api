"""End to end through HTTP: real FFmpeg, fake ElevenLabs and Claude (no credits used)."""
import asyncio
import hashlib
import json
import os
import threading
import time

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.costs import CostError
from app.detector import ProgramStartDetector
from app.elevenlabs import TranscriptionError
from app.main import create_app
from fakes import DEFAULT_MODEL, FakeAnthropic, FakeTranscriber, answer, anthropic, api_error, claude_json, scribe


@pytest.fixture
def build(tmp_path):
    def factory(transcriber=None, claude=None, **overrides):
        options = {"elevenlabs_api_key": "el-key", "anthropic_api_key": "an-key", "data_dir": tmp_path / "data"}
        settings = Settings(**{**options, **overrides})
        transcriber = transcriber or FakeTranscriber()
        claude = claude or FakeAnthropic()
        app = create_app(settings, transcriber=transcriber, detector=ProgramStartDetector(settings, client=claude))
        return TestClient(app), transcriber, claude
    return factory


def upload(client, path, **params):
    with path.open("rb") as handle:
        return client.post("/v1/program-start", params=params, files={"file": (path.name, handle, "video/mp4")})


def test_one_upload_returns_where_the_programme_starts(build, media_files, tmp_path):
    client, transcriber, claude = build()
    with client:
        response = upload(client, media_files["video"])
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["id"] == hashlib.sha256(media_files["video"].read_bytes()).hexdigest()
        assert body["media_type"] == "video" and body["filename"] == "clip.mp4"
        assert body["duration_seconds"] == pytest.approx(3, abs=0.2)
        # The announced start is the middle of the recording; the part after it is analysed first.
        assert body["anchor_seconds"] == pytest.approx(1.5, abs=0.1) and body["passes"] == 1
        assert body["analyzed_from_seconds"] == pytest.approx(1.5, abs=0.1)
        assert body["analyzed_to_seconds"] == pytest.approx(3, abs=0.2)
        assert body["analyzed_seconds"] == pytest.approx(1.5, abs=0.2) and body["analysis_limit_seconds"] == 1800
        # The fake transcript (relative to the part) has two utterances, one ending at 1.95 s and the next
        # starting at 2.0 s; Claude says the show starts on the second: the cut is in the gap, 1.5 s in.
        assert body["program_start"] == {"found": True, "status": "found", "seconds": pytest.approx(3.475, abs=0.1),
                                         "timestamp": body["program_start"]["timestamp"],
                                         "title": "Шоу", "keywords": ["реалити", "игра"]}
        assert body["program_start"]["timestamp"].startswith("00:00:03.")
        assert body["detection"] == {"status": "complete", "model": DEFAULT_MODEL}
        assert body["transcript"] == {"language": "bul", "utterances": 2, "sounds": 0, "speech_seconds": 2.5}
        assert body["cached"] is False and {"extract", "transcribe", "detect", "total"} <= set(body["timings_ms"])
        assert len(transcriber.calls) == 1 and len(claude.calls) == 1
        assert list((tmp_path / "data" / "tmp").iterdir()) == []  # upload and audio removed


def test_identical_upload_is_served_from_cache_without_provider_calls(build, media_files):
    client, transcriber, claude = build()
    with client:
        first = upload(client, media_files["audio"]).json()
        second = upload(client, media_files["audio"]).json()
    assert second["cached"] is True and second["program_start"] == first["program_start"]
    assert second["media_type"] == "audio" and second["cost"]["request"]["usd"] == 0
    assert len(transcriber.calls) == 1 and len(claude.calls) == 1


def test_the_analysis_starts_at_the_middle_of_the_recording(build, media_files):
    # The file declares ~12 s but holds 75 s of audio: its real length is measured, so the
    # announced start is taken at 37.5 s and the part after it (37.5 s, to the end) is analysed
    # first. With a one-minute window nothing beyond that part is extracted, sent or billed.
    client, transcriber, _ = build(analysis_minutes=1)
    with client:
        body = upload(client, media_files["lying_long"]).json()
        detail = client.post("/v1/spending/media", json={"id": body["id"]}).json()
    assert body["duration_seconds"] == pytest.approx(75, abs=0.5) and body["anchor_seconds"] == pytest.approx(37.5, abs=0.3)
    assert body["analyzed_from_seconds"] == pytest.approx(37.5, abs=0.3) and body["analyzed_to_seconds"] == pytest.approx(75, abs=0.5)
    assert body["analyzed_seconds"] == pytest.approx(37.5, abs=0.5) and body["analysis_limit_seconds"] == 60
    assert body["analysis_step_seconds"] == 60 and body["passes"] == 1
    assert transcriber.durations == [pytest.approx(37.5, abs=0.5)]
    record = detail["records"][0]
    assert record["purpose"] == "transcription" and record["usage"]["source"] == "measured"
    assert record["usage"]["audio_seconds"] == pytest.approx(37.5, abs=0.5)
    assert record["detail"]["from_seconds"] == pytest.approx(37.5, abs=0.3)
    assert body["cost"]["request"]["services"]["elevenlabs"] == pytest.approx(37.5 * 0.20 / 3600, abs=1e-5)


def test_the_part_before_the_anchor_is_transcribed_only_when_the_start_is_not_after_it(build, media_files):
    # A 75-second recording: 37.5 s after the middle first (one-minute steps), then the 37.5 s before it.
    client, transcriber, claude = build(analysis_minutes=2, analysis_step_minutes=1)
    with client:
        # The show starts in the part after the anchor: one transcription, one Claude request.
        body = upload(client, media_files["lying_long"]).json()
        assert body["passes"] == 1 and body["analyzed_seconds"] == pytest.approx(37.5, abs=0.5)
        # The anchor (the measured middle) plus the gap between the fake utterances at 1.95-2.0 s.
        assert body["program_start"]["seconds"] == pytest.approx(body["anchor_seconds"] + 1.975, abs=0.002)
        assert transcriber.durations == [pytest.approx(37.5, abs=0.5)] and len(claude.calls) == 1
        assert body["cost"]["request"]["requests"] == 2

    # The same recording when the show is already running after the anchor: the part before is
    # added and Claude reads the whole transcript, in time order, with every time absolute.
    claude = FakeAnthropic(lambda request: answer(status="already_running") if len(claude.calls) == 1 else answer(5))
    transcriber = FakeTranscriber()
    client, _, _ = build(transcriber=transcriber, claude=claude, analysis_minutes=2, analysis_step_minutes=1,
                         data_dir=media_files["video"].parent / "two-steps")
    with client:
        response = upload(client, media_files["lying_long"], stream="true")
        events = [json.loads(line) for line in response.text.splitlines()]
        body = events[-1]["result"]
        records = client.post("/v1/spending/media", json={"id": body["id"]}).json()["records"]
        job = client.post("/v1/spending").json()["jobs"][0]
    # Every provider request says which step or pass it was, and the job sums them up.
    assert [(r["purpose"], r["detail"].get("step") or r["detail"].get("pass")) for r in records] == [
        ("transcription", 1), ("detection", 1), ("transcription", 2), ("detection", 2)]
    assert records[0]["detail"]["from_seconds"] == pytest.approx(37.5, abs=0.3)
    assert records[2]["detail"]["from_seconds"] == 0 and records[2]["detail"]["to_seconds"] == pytest.approx(37.5, abs=0.5)
    assert records[3]["detail"]["from_seconds"] == 0 and records[3]["detail"]["to_seconds"] == pytest.approx(75, abs=0.5)
    assert all(r["job"] == body["job"] for r in records)
    assert job["job"] == body["job"] and job["purpose_requests"] == {"transcription": 2, "detection": 2}
    assert job["audio_seconds"] == pytest.approx(75, abs=1)
    assert transcriber.durations == [pytest.approx(37.5, abs=0.5), pytest.approx(37.5, abs=0.5)]
    assert len(claude.calls) == 2
    lines = claude.calls[1]["messages"][0]["content"].splitlines()
    assert lines[0].startswith("Lines 0:00 to 1:15 of one recording, lines 1 to 6:")
    assert lines[0].endswith("The show was announced to start at 0:37; it often starts later.")
    # Header, blank line, then the lines: the part before the anchor comes first, with a marker for the gap.
    assert lines[2].startswith("1 [0:00] Здравейте") and lines[4] == "3 [0:02] [no speech for 35 s]"
    assert lines[5].startswith("4 [0:37] Здравейте") and lines[7] == "6 [0:40] [no speech for 35 s]"
    assert body["passes"] == 2 and body["analyzed_seconds"] == pytest.approx(75, abs=1)
    assert body["analyzed_from_seconds"] == 0 and body["analyzed_to_seconds"] == pytest.approx(75, abs=0.5)
    assert body["program_start"]["found"] is True
    assert body["program_start"]["seconds"] == pytest.approx(body["anchor_seconds"] + 1.975, abs=0.002)   # line 5: after the anchor
    stages = [(e["stage"], e.get("pass"), e.get("direction")) for e in events if e["event"] == "progress"]
    assert [s for s in stages if s[1]] == [("transcribing", 1, "after"), ("detecting", 1, None),
                                           ("transcribing", 2, "before"), ("detecting", 2, None)]
    second = next(e for e in events if e.get("stage") == "transcribing" and e.get("pass") == 2)
    assert second["from_seconds"] == 0 and second["to_seconds"] == pytest.approx(37.5, abs=0.5)
    cost = body["cost"]["request"]
    assert cost["requests"] == 4 and cost["services"]["elevenlabs"] == pytest.approx(75 * 0.20 / 3600, abs=1e-4)


def test_an_explicit_anchor_moves_the_analysed_part(build, media_files):
    client, transcriber, claude = build(analysis_minutes=2, analysis_step_minutes=1)
    with client:
        body = upload(client, media_files["lying_long"], anchor=10).json()
        assert body["anchor_seconds"] == 10 and body["analyzed_from_seconds"] == 10
        assert body["analyzed_to_seconds"] == pytest.approx(70, abs=0.1) and body["passes"] == 1
        assert body["program_start"]["timestamp"] == "00:00:11.975"
        # Another anchor for the same file is another analysis; the same anchor is served from the store.
        again = upload(client, media_files["lying_long"], anchor=20).json()
        assert again["anchor_seconds"] == 20 and again["cached"] is False
        assert upload(client, media_files["lying_long"], anchor=20).json()["cached"] is True
        assert upload(client, media_files["lying_long"], anchor=100).status_code == 422   # beyond the end
        assert upload(client, media_files["lying_long"], anchor=-1).status_code == 422
    assert transcriber.durations == [pytest.approx(60, abs=0.1), pytest.approx(55, abs=0.5)]
    assert len(claude.calls) == 2


def test_a_claude_failure_in_the_second_pass_keeps_every_paid_transcript(build, media_files):
    def handler(request):
        if len(claude.calls) == 1:
            return answer(status="already_running")
        return api_error(anthropic.InternalServerError, 500)
    claude = FakeAnthropic(handler)
    transcriber = FakeTranscriber()
    client, _, _ = build(transcriber=transcriber, claude=claude, analysis_minutes=2, analysis_step_minutes=1)
    with client:
        failed = upload(client, media_files["lying_long"])
        assert failed.status_code == 502 and "server error" in failed.json()["detail"]
        assert len(transcriber.calls) == 2   # both parts were transcribed before Claude failed
        # On retry neither part is transcribed again, and the first pass's answer is reused.
        claude.handler = lambda request: answer(5)
        body = upload(client, media_files["lying_long"]).json()
        jobs = client.post("/v1/spending").json()["jobs"]
        detail = client.get(f"/v1/spending/{body['id']}").json()
    assert len(transcriber.calls) == 2 and len(claude.calls) == 5   # 1 + 3 failed attempts + 1
    assert body["passes"] == 2 and body["program_start"]["seconds"] == pytest.approx(body["anchor_seconds"] + 1.975, abs=0.002)
    assert body["cost"]["request"]["requests"] == 1   # only the successful Claude request was paid for this time
    # The two runs are two jobs in the records: the first paid both parts and one pass, the retry one pass.
    assert [job["purpose_requests"] for job in jobs] == [{"transcription": 0, "detection": 1}, {"transcription": 2, "detection": 1}]
    assert jobs[0]["job"] == body["job"] != jobs[1]["job"]
    # The recording's own spending page lists the same two jobs and all four paid requests.
    assert [job["job"] for job in detail["jobs"]] == [jobs[0]["job"], jobs[1]["job"]] and detail["requests"] == 4


def test_a_changed_analysis_window_does_not_reuse_the_old_transcript(build, media_files):
    client, transcriber, claude = build(analysis_minutes=1)
    with client:
        upload(client, media_files["video"])
    client, _, _ = build(analysis_minutes=2, transcriber=transcriber, claude=claude)
    with client:
        body = upload(client, media_files["video"]).json()
    assert body["cached"] is False and body["analysis_limit_seconds"] == 120
    assert len(transcriber.calls) == 2 and len(claude.calls) == 2


def test_raw_body_upload_works_for_simple_clients(build, media_files):
    client, _, _ = build()
    with client:
        response = client.post("/v1/program-start", content=media_files["video"].read_bytes(),
                               headers={"Content-Type": "application/octet-stream", "X-Filename": "phone%20clip.mov"})
    assert response.status_code == 200
    assert response.json()["filename"] == "phone clip.mov"


def test_raw_upload_accepts_an_unencoded_utf8_filename(build, media_files):
    client, _, _ = build()
    with client:
        response = client.post("/v1/program-start", content=media_files["video"].read_bytes(),
                               headers={"Content-Type": "application/octet-stream",
                                        "X-Filename": "запис.mp4".encode("utf-8")})
    assert response.status_code == 200 and response.json()["filename"] == "запис.mp4"


def test_stream_mode_reports_progress_then_result(build, media_files):
    client, _, _ = build()
    with client:
        response = upload(client, media_files["video"], stream="true")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/x-ndjson")
    events = [json.loads(line) for line in response.text.splitlines()]
    assert events[0]["event"] == "accepted" and events[-1]["event"] == "result"
    stages = [e["stage"] for e in events if e["event"] == "progress"]
    for stage in ("extracting", "transcribing", "detecting"):
        assert stage in stages
    transcribing = next(e for e in events if e.get("stage") == "transcribing" and "to_seconds" in e)
    assert transcribing["pass"] == 1 and transcribing["direction"] == "after"
    assert transcribing["from_seconds"] == pytest.approx(1.5, abs=0.1) and transcribing["to_seconds"] == pytest.approx(3, abs=0.2)
    assert events[-1]["result"]["passes"] == 1
    assert events[-1]["result"]["program_start"]["timestamp"].startswith("00:00:03.")


def test_finished_results_can_be_fetched_by_id(build, media_files):
    client, _, _ = build()
    with client:
        body = upload(client, media_files["video"]).json()
        fetched = client.get(f"/v1/program-start/{body['id']}")
        assert fetched.status_code == 200
        assert fetched.json()["program_start"] == body["program_start"] and fetched.json()["cached"] is True
        assert fetched.json()["cost"]["media"] == body["cost"]["media"]
        assert client.get(f"/v1/program-start/{'0' * 64}").status_code == 404
        assert client.get("/v1/program-start/not-a-hash").status_code == 422


def test_api_keys_protect_everything_except_health_and_ui(build, media_files):
    client, transcriber, _ = build(api_keys=("secret-one", "secret-two"))
    with client:
        assert upload(client, media_files["video"]).status_code == 401
        assert client.get(f"/v1/program-start/{'0' * 64}").status_code == 401
        assert client.get("/v1/usage").status_code == 401
        assert client.get("/v1/usage", headers={"X-API-Key": "wrong"}).status_code == 401
        assert client.get("/v1/usage", headers={"X-API-Key": "secret-two"}).status_code == 200
        assert client.get("/v1/usage", headers={"Authorization": "Bearer secret-one"}).status_code == 200
        assert client.post("/v1/spending").status_code == 401
        assert client.post("/v1/spending/media", json={"id": "0" * 64}).status_code == 401
        assert client.get(f"/v1/spending/{'0' * 64}").status_code == 401
        assert client.get(f"/v1/spending/{'0' * 64}", headers={"X-API-Key": "secret-two"}).status_code == 404
        assert client.post("/v1/spending", headers={"X-API-Key": "secret-two"}).status_code == 200
        assert client.post("/v1/spending/media", json={"id": "0" * 64}, headers={"X-API-Key": "secret-two"}).status_code == 404
        assert client.get("/health").json()["auth_required"] is True
        assert client.get("/").status_code == 200
    assert transcriber.calls == []


def test_claude_failure_answers_502_and_keeps_the_paid_transcript(build, media_files):
    claude = FakeAnthropic(lambda request: api_error(anthropic.AuthenticationError, 401))
    client, transcriber, _ = build(claude=claude)
    with client:
        failed = upload(client, media_files["video"])
        assert failed.status_code == 502 and "ANTHROPIC_API_KEY" in failed.json()["detail"]
        assert client.get(f"/v1/program-start/{hashlib.sha256(media_files['video'].read_bytes()).hexdigest()}").status_code == 404
        streamed = upload(client, media_files["video"], stream="true")
        last = json.loads(streamed.text.splitlines()[-1])
        assert last["event"] == "error" and last["status"] == 502
        # Once Claude works again only its request is repeated: the transcription is kept.
        claude.handler = lambda request: answer(1)
        body = upload(client, media_files["video"]).json()
    # Line 1 opens the analysed part, which starts at the anchor (the middle of the 3 s clip).
    assert body["program_start"]["found"] is True and body["program_start"]["seconds"] == pytest.approx(1.5, abs=0.1)
    assert body["cached"] is False
    assert body["cost"]["request"]["requests"] == 1 and body["cost"]["request"]["services"]["elevenlabs"] == 0
    assert len(transcriber.calls) == 1 and len(claude.calls) == 3


@pytest.mark.parametrize("status", ["not_started", "already_running"])
def test_a_show_start_outside_the_analysed_parts_is_a_valid_answer(build, media_files, status):
    claude = FakeAnthropic(lambda request: answer(status=status, title="", keywords=["реклами", "новини"]))
    client, transcriber, _ = build(claude=claude)
    with client:
        body = upload(client, media_files["video"]).json()
    # Both parts were tried (after the anchor, then before it) and Claude read the transcript twice.
    assert body["passes"] == 2 and len(transcriber.calls) == 2 and len(claude.calls) == 2
    assert body["analyzed_from_seconds"] == 0 and body["analyzed_to_seconds"] == pytest.approx(3, abs=0.2)
    assert body["program_start"] == {"found": False, "status": status, "seconds": None, "timestamp": None, "title": "",
                                     "keywords": ["реклами", "новини"]}
    assert body["detection"]["status"] == "complete"


def test_silent_recording_is_not_sent_to_claude(build, media_files):
    client, _, claude = build(transcriber=FakeTranscriber(result={"words": []}))
    with client:
        body = upload(client, media_files["video"]).json()
    assert body["detection"] == {"status": "skipped", "model": None} and body["passes"] == 2
    assert body["program_start"] == {"found": False, "status": "no_speech", "seconds": None, "timestamp": None,
                                     "title": "", "keywords": []}
    assert body["transcript"]["utterances"] == 0 and claude.calls == []
    assert body["cost"]["request"]["services"]["anthropic"] == 0


def test_tagged_sounds_reach_claude_and_can_be_the_start(build, media_files):
    words = scribe()["words"] + [{"type": "audio_event", "text": "(music)", "start": 3.5, "end": 9.0}]
    claude = FakeAnthropic(lambda request: answer(3))
    client, _, _ = build(transcriber=FakeTranscriber(result={"words": words}), claude=claude)
    with client:
        body = upload(client, media_files["video"]).json()
    assert claude.calls[0]["messages"][0]["content"].splitlines()[-1] == "3 [0:05] (sound: music)"   # 3.5 s + the 1.5 s anchor
    # The last word ends at 2.55 s and the music starts at 3.5 s into the part: no silence measured, so the middle of the gap.
    assert body["program_start"]["seconds"] == pytest.approx(1.5 + 3.025, abs=0.1)
    assert body["transcript"]["sounds"] == 1


@pytest.mark.parametrize("name, status", [("text", 415), ("playlist", 415), ("silent_video", 422)])
def test_unusable_files_are_rejected_before_paid_calls(build, media_files, name, status):
    client, transcriber, claude = build()
    with client:
        response = upload(client, media_files[name])
    assert response.status_code == status and response.json()["detail"]
    assert transcriber.calls == [] and claude.calls == []


def test_upload_limits_are_enforced(build, tmp_path):
    client, _, _ = build(max_upload_mb=1)
    with client:
        response = client.post("/v1/program-start", content=b"x" * (1024 * 1024 + 1),
                               headers={"Content-Type": "application/octet-stream"})
        assert response.status_code == 413
        assert client.post("/v1/program-start", content=b"").status_code == 400
        assert list((tmp_path / "data" / "tmp").iterdir()) == []


def test_provider_errors_map_to_gateway_statuses(build, media_files):
    failing = FakeTranscriber(error=TranscriptionError("ElevenLabs rejected el-key.", 502))
    client, _, claude = build(transcriber=failing)
    with client:
        response = upload(client, media_files["video"])
        assert response.status_code == 502
        assert "el-key" not in response.text and "[redacted]" in response.text
        streamed = upload(client, media_files["audio"], stream="true")
    last = json.loads(streamed.text.splitlines()[-1])
    assert last == {"event": "error", "status": 502, "detail": "ElevenLabs rejected [redacted]."}
    assert claude.calls == []


def test_missing_provider_keys_are_reported_before_upload(build, media_files):
    client, transcriber, _ = build(elevenlabs_api_key="")
    with client:
        response = upload(client, media_files["video"])
        assert response.status_code == 503 and "ELEVENLABS_API_KEY" in response.json()["detail"]
        health = client.get("/health").json()
    assert health["status"] == "degraded" and health["transcription_configured"] is False
    settings = Settings(elevenlabs_api_key="el-key", data_dir=media_files["video"].parent / "no-claude")
    client = TestClient(create_app(settings, transcriber=transcriber))
    with client:
        response = upload(client, media_files["video"])
        assert response.status_code == 503 and "ANTHROPIC_API_KEY" in response.json()["detail"]
        assert client.get("/health").json()["anthropic_configured"] is False
    assert transcriber.calls == []


def test_an_unpriced_model_is_refused_at_startup(tmp_path):
    settings = Settings(elevenlabs_api_key="el-key", anthropic_api_key="an-key", data_dir=tmp_path,
                        anthropic_model="claude-opus-4-1")
    with pytest.raises(CostError, match="price list"):
        create_app(settings, transcriber=FakeTranscriber())


def test_health_docs_and_ui(build):
    client, _, _ = build()
    with client:
        health = client.get("/health").json()
        assert health["status"] == "ok" and health["ffmpeg_available"] and health["auth_required"] is False
        assert health["model"] == DEFAULT_MODEL and health["effort"] == "medium"
        assert health["analysis_minutes"] == 30 and health["analysis_step_minutes"] == 15
        spec = client.get("/openapi.json").json()
        body = spec["paths"]["/v1/program-start"]["post"]["requestBody"]["content"]
        assert body["multipart/form-data"]["schema"]["properties"]["file"]["format"] == "binary"
        assert "/v1/subtitles" not in spec["paths"]
        assert client.get("/docs").status_code == 200
        assert "<title>" in client.get("/").text
    client, _, _ = build(web_ui=False)
    with client:
        assert client.get("/", follow_redirects=False).headers["location"] == "/docs"


class HeldTranscriber(FakeTranscriber):
    """Waits until released, so several requests can be in flight at once."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.release = threading.Event()

    async def __call__(self, audio_path):
        while not self.release.is_set():
            await asyncio.sleep(0.01)
        return await super().__call__(audio_path)


def send_together(client, transcriber, requests):
    """POST (path, filename) requests in parallel while transcription is held."""
    results = [None] * len(requests)

    def send(index, path, filename):
        with path.open("rb") as handle:
            results[index] = client.post("/v1/program-start", files={"file": (filename, handle, "video/mp4")})
    threads = [threading.Thread(target=send, args=(i, *request)) for i, request in enumerate(requests)]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + 10
    while not client.app.state.service.jobs and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.4)  # let the other uploads arrive and join
    transcriber.release.set()
    for thread in threads:
        thread.join(20)
    return results


def test_concurrent_identical_uploads_share_one_transcription_and_one_detection(build, media_files):
    transcriber = HeldTranscriber()
    client, _, claude = build(transcriber=transcriber)
    with client:
        results = send_together(client, transcriber, [(media_files["video"], "clip.mp4")] * 3)
    assert [r.status_code for r in results] == [200, 200, 200]
    assert len({json.dumps(r.json()["program_start"]) for r in results}) == 1
    assert len(transcriber.calls) == 1 and len(claude.calls) == 1


def test_joined_requests_get_their_own_filename(build, media_files):
    transcriber = HeldTranscriber()
    client, _, _ = build(transcriber=transcriber)
    with client:
        alice, bob = send_together(client, transcriber, [
            (media_files["video"], "alice-private-recording.mp4"), (media_files["video"], "bob.mp4")])
    assert alice.json()["filename"] == "alice-private-recording.mp4" and bob.json()["filename"] == "bob.mp4"


def test_startup_only_removes_stale_temporary_uploads(build, tmp_path):
    work = tmp_path / "data" / "tmp"
    fresh, stale = work / "another-process-upload", work / "crash-leftover"
    for folder in (fresh, stale):
        folder.mkdir(parents=True)
        (folder / "upload").write_bytes(b"x")
    hours_ago = time.time() - 4 * 3600
    os.utime(stale, (hours_ago, hours_ago))
    client, _, _ = build()
    with client:
        pass
    assert fresh.is_dir() and not stale.exists()


# ----- what it cost -------------------------------------------------------------
def test_every_provider_request_is_priced_and_reported(build, media_files):
    transcriber = FakeTranscriber(result={**scribe(), "audio_duration_secs": 90.0})
    client, _, claude = build(transcriber=transcriber)
    transcription = 90 * 0.20 / 3600                 # Scribe v2: $0.20 per audio hour, pro rata
    detection = (500 * 4 + 100 * 20) / 1e6           # Opus 5.5: $4 / $20 per MTok (the fake answers 500 in, 100 out)
    with client:
        body = upload(client, media_files["gapped"]).json()
        cost = body["cost"]
        assert cost["currency"] == "USD" and cost["request"]["requests"] == 2
        assert cost["request"]["usd"] == pytest.approx(transcription + detection, abs=1e-6)
        assert cost["request"]["services"]["elevenlabs"] == pytest.approx(transcription, abs=1e-6)
        assert cost["request"]["services"]["anthropic"] == pytest.approx(detection, abs=1e-6)
        assert cost["media"] == cost["request"]
        assert all(call["service_tier"] == "standard_only" for call in claude.calls)   # the standard rates always apply
        assert isinstance(body["job"], str) and len(body["job"]) == 16   # names this run in the spending records

        # Served from the cache: nothing new is spent, and the file's total is unchanged.
        again = upload(client, media_files["gapped"]).json()
        assert again["cached"] is True and again["cost"]["request"]["usd"] == 0 and again["job"] is None
        assert again["cost"]["media"] == cost["media"]
        fetched = client.get(f"/v1/program-start/{body['id']}").json()
        assert fetched["cost"]["request"]["requests"] == 0 and fetched["cost"]["media"] == cost["media"]

        summary = client.post("/v1/spending").json()
        assert summary["total_usd"] == pytest.approx(cost["media"]["usd"], abs=1e-6)
        assert summary["requests"] == 2 and summary["media_count"] == 1 and summary["unpriced_requests"] == 0
        assert summary["services"]["elevenlabs"]["audio_seconds"] == 90.0
        assert summary["services"]["anthropic"]["input_tokens"] == 500
        assert summary["services"]["anthropic"]["output_tokens"] == 100
        assert summary["purposes"]["detection"]["usd"] == pytest.approx(detection, abs=1e-6)
        assert summary["purposes"]["transcription"]["usd"] == pytest.approx(transcription, abs=1e-6)
        assert summary["models"]["scribe_v2"]["requests"] == 1 and summary["models"][DEFAULT_MODEL]["requests"] == 1
        assert summary["pricing"]["elevenlabs"]["scribe_usd_per_audio_hour"] == 0.2
        assert summary["pricing"]["anthropic_usd_per_mtok"][DEFAULT_MODEL][0]["input"] == 4
        row = summary["media"][0]
        assert row["id"] == body["id"] and row["filename"] == "gapped.m4a"
        assert row["duration_seconds"] == pytest.approx(3, abs=0.1)
        assert row["purposes"]["transcription"] == pytest.approx(transcription, abs=1e-6)
        assert row["purposes"]["detection"] == pytest.approx(detection, abs=1e-6)
        # ...and one entry per job: this run, with one transcription step and one Claude pass.
        assert summary["job_count"] == 1 and len(summary["jobs"]) == 1
        job = summary["jobs"][0]
        assert job["job"] == body["job"] and job["media_id"] == body["id"] and job["filename"] == "gapped.m4a"
        assert job["purpose_requests"] == {"transcription": 1, "detection": 1} and job["requests"] == 2
        assert job["audio_seconds"] == 90.0 and job["prompt_tokens"] == 500 and job["output_tokens"] == 100
        assert job["usd"] == pytest.approx(cost["request"]["usd"], abs=1e-6)

        detail = client.get(f"/v1/spending/{body['id']}").json()
        assert detail == client.post("/v1/spending/media", json={"id": body["id"]}).json()   # the same, as a GET
        assert detail["id"] == body["id"] and detail["usd"] == pytest.approx(cost["media"]["usd"], abs=1e-6)
        assert [j["job"] for j in detail["jobs"]] == [body["job"]] and detail["jobs"][0]["purpose_requests"] == {"transcription": 1, "detection": 1}
        assert client.get(f"/v1/spending/{'0' * 64}").status_code == 404
        assert client.get("/v1/spending/nope").status_code == 422
        assert [r["purpose"] for r in detail["records"]] == ["transcription", "detection"]
        assert [r["job"] for r in detail["records"]] == [body["job"], body["job"]]
        assert detail["records"][0]["usage"] == {"audio_seconds": 90.0, "source": "audio_duration_secs"}
        assert detail["records"][0]["detail"] == {"step": 1, "from_seconds": pytest.approx(1.5, abs=0.1),
                                                  "to_seconds": pytest.approx(3, abs=0.2)}
        assert detail["records"][1]["detail"] == {"pass": 1, "from_seconds": pytest.approx(1.5, abs=0.1),
                                                  "to_seconds": pytest.approx(3, abs=0.2)}
        assert detail["records"][1]["usage"]["input_tokens"] == 500 and detail["records"][1]["model"] == DEFAULT_MODEL
        assert detail["records"][1]["cost_usd"] == pytest.approx(detection)
        assert client.post("/v1/spending/media", json={"id": "0" * 64}).status_code == 404
        assert client.post("/v1/spending/media", json={"id": "nope"}).status_code == 422
        assert client.post("/v1/spending", json={"media_id": "0" * 64}).json()["requests"] == 0
        assert client.post("/v1/spending", json={"limit": 0}).status_code == 422

    # The records are on disk: a restarted server reports the same totals.
    client, _, _ = build()
    with client:
        restarted = client.post("/v1/spending", json={}).json()
    assert restarted["total_usd"] == summary["total_usd"] and restarted["requests"] == 2
    assert restarted["media"] == summary["media"]


def test_transcription_is_billed_on_the_measured_length_when_scribe_reports_none(build, media_files):
    client, _, _ = build()
    with client:
        body = upload(client, media_files["audio"]).json()
        detail = client.post("/v1/spending/media", json={"id": body["id"]}).json()
    record = detail["records"][0]
    assert record["usage"]["source"] == "measured"
    assert record["usage"]["audio_seconds"] == pytest.approx(body["analyzed_seconds"], abs=1e-3)
    assert body["cost"]["request"]["services"]["elevenlabs"] == pytest.approx(body["analyzed_seconds"] * 0.20 / 3600, abs=1e-6)


def test_a_cheaper_model_is_priced_at_its_own_rates(build, media_files):
    claude = FakeAnthropic(lambda request: answer(2, model="claude-haiku-5-5"))
    client, _, _ = build(claude=claude, anthropic_model="claude-haiku-5-5")
    with client:
        body = upload(client, media_files["video"]).json()
        health = client.get("/health").json()
    assert claude.calls[0]["model"] == "claude-haiku-5-5" and health["model"] == "claude-haiku-5-5"
    assert body["detection"]["model"] == "claude-haiku-5-5"
    assert body["cost"]["request"]["services"]["anthropic"] == pytest.approx((500 * 0.10 + 100 * 0.50) / 1e6, abs=1e-9)


def test_the_scribe_rate_is_configurable(build, media_files):
    client, _, _ = build(elevenlabs_usd_per_hour=0.40)
    with client:
        body = upload(client, media_files["audio"]).json()
        summary = client.post("/v1/spending").json()
    assert body["cost"]["request"]["services"]["elevenlabs"] == pytest.approx(body["analyzed_seconds"] * 0.40 / 3600, abs=1e-6)
    assert summary["pricing"]["elevenlabs"]["scribe_usd_per_audio_hour"] == 0.4


def test_usage_reports_the_claude_spending_cap(build, media_files):
    client, _, _ = build(anthropic_budget_usd=5)
    with client:
        before = client.get("/v1/usage").json()
        upload(client, media_files["video"])
        after = client.get("/v1/usage").json()
    assert before == {"cap_usd": 5.0, "charged_usd": 0.0, "reserved_usd": 0.0, "remaining_usd": 5.0, "currency": "USD"}
    assert after["charged_usd"] == pytest.approx((500 * 4 + 100 * 20) / 1e6) and after["reserved_usd"] == 0
