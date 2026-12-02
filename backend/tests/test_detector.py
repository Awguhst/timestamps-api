"""Show start detection: line numbers in, an exact time out, every request accounted."""
import asyncio

import pytest

from app import detector as det
from app.config import Settings
from app.costs import CostError
from app.detector import DetectionError, ProgramStartDetector
from fakes import DEFAULT_MODEL, FakeAnthropic, answer, anthropic, api_error, claude_json


def speech(count: int, length: float = 2.0, gap: float = 1.0, offset: float = 0.0) -> list[dict]:
    """``count`` utterances of ``length`` seconds with ``gap`` seconds of nothing between them."""
    return [{"kind": "speech", "start": round(offset + i * (length + gap), 3),
             "end": round(offset + i * (length + gap) + length, 3), "text": f"Реплика {i + 1}"} for i in range(count)]


def sound(start: float, end: float, text: str = "music") -> dict:
    return {"kind": "sound", "start": start, "end": end, "text": text}


def make(tmp_path, handler, budget=20.0, **overrides):
    client = FakeAnthropic(handler)
    settings = Settings(anthropic_api_key="test-key", data_dir=tmp_path, anthropic_budget_usd=budget, **overrides)
    return ProgramStartDetector(settings, client=client), client


def detect(detector, segments, silences=(), window=None, anchor=0.0, **options):
    if window is None:
        window = (0.0, max((s["end"] for s in segments), default=0.0))
    return asyncio.run(detector.detect(segments, list(silences), window, anchor, label="test", **options))


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch):
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda seconds: real_sleep(0))


# ----- the lines Claude reads ------------------------------------------------------
def test_transcript_lines_are_numbered_and_show_the_minute():
    items = det.transcript_items([{"kind": "speech", "start": 65.9, "end": 67.0, "text": "Здравейте  на\nвсички"}], [], (0.0, 67.0))
    # Nobody speaks for the first minute, so that stretch gets its own line before the words.
    assert det.transcript_lines(items) == "1 [0:00] [no speech for 66 s]\n2 [1:05] Здравейте на всички"
    assert det.transcript_lines(items, first=12).startswith("12 [0:00]")
    assert det.clock(1277.27) == "21:17" and det.clock(0) == "0:00"


def test_transcript_items_mark_long_gaps_silences_and_sounds():
    spoken = [{"kind": "speech", "start": 2.0, "end": 4.0, "text": "Едно"}, {"kind": "speech", "start": 5.0, "end": 6.0, "text": "Две"},
              {"kind": "speech", "start": 9.0, "end": 10.0, "text": "Три"}, {"kind": "speech", "start": 40.0, "end": 41.0, "text": "Четири"}]
    silences = [(4.2, 4.6), (6.3, 8.1), (12.0, 15.0), (16.0, 16.4)]
    items = det.transcript_items(spoken, silences, (0.0, 70.0))
    assert [i["kind"] for i in items] == ["speech", "speech", "gap", "speech", "gap", "speech", "gap"]
    assert items[2] == {"kind": "gap", "start": 6.0, "end": 9.0, "text": "[1.8 s of silence]"}
    assert items[4] == {"kind": "gap", "start": 10.0, "end": 40.0, "text": "[no speech for 30 s, including 3.0 s of silence]"}
    assert items[6] == {"kind": "gap", "start": 41.0, "end": 70.0, "text": "[no speech for 29 s]"}
    # Short gaps with only a brief pause are ordinary speech and get no line.
    assert [i["kind"] for i in det.transcript_items(spoken[:2], silences, (0.0, 6.0))] == ["speech", "speech"]
    # A part that starts long before anyone speaks gets a leading marker; one that starts at the words does not.
    late = [{"kind": "speech", "start": 1220.0, "end": 1221.0, "text": "Хей"}]
    assert det.transcript_items(late, [], (1200.0, 1221.0))[0]["text"] == "[no speech for 20 s]"
    assert [i["kind"] for i in det.transcript_items(late, [], (1220.0, 1221.0))] == ["speech"]
    # Tagged sounds are lines of their own, after the marker that begins at the same moment
    # (and the 1.8 s silence before anyone speaks gets a leading marker).
    with_music = det.transcript_items(spoken[2:] + [sound(10.0, 38.0)], silences, (0.0, 41.0))
    assert [(i["kind"], i["start"]) for i in with_music] == [("gap", 0.0), ("speech", 9.0), ("gap", 10.0), ("sound", 10.0), ("speech", 40.0)]
    assert det.transcript_lines(with_music).splitlines()[3] == "4 [0:10] (sound: music)"


def test_cut_point_prefers_the_longest_silence_inside_the_window():
    silences = [(0.5, 0.9), (10.2, 10.5), (12.0, 13.6), (14.0, 14.1), (20.0, 25.0)]
    assert det.cut_point((10.0, 15.0), silences) == pytest.approx(12.8)   # middle of 12.0–13.6
    assert det.cut_point((13.0, 15.0), silences) == pytest.approx(13.3)   # a silence running into the window
    assert det.cut_point((15.0, 19.0), silences) == pytest.approx(17.0)   # no silence: the middle of the gap
    assert det.cut_point((30.0, 31.0), []) == pytest.approx(30.5)
    assert det.cut_point((5.0, 4.0), silences) == 5.0                     # overlapping speech: no gap


def test_locate_turns_a_line_into_the_exact_moment():
    silences = [(14.4, 14.6)]  # inside the gap between line 5 (ends 14.0) and line 6 (starts 15.0)
    items = det.transcript_items(speech(10), silences, (0.0, 31.0))   # line n spans [3(n-1), 3(n-1)+2]; no markers
    assert len(items) == 10
    assert det.locate(1, items, silences) == (0.0, [0.0, 0.0])                # the part opens with the show
    assert det.locate(6, items, silences) == (pytest.approx(14.5), [14.0, 15.0])
    assert det.locate(9, items, []) == (pytest.approx(23.5), [23.0, 24.0])  # no silence measured: the middle
    # A part that begins in the middle of the recording: the first line is searched from the part's start.
    later = det.transcript_items(speech(3, offset=1203.0), [(1201.0, 1202.5)], (1200.0, 1212.0))
    assert later[0]["text"] == "[1.5 s of silence]"
    assert det.locate(2, later, [(1201.0, 1202.5)], 1200.0) == (pytest.approx(1201.75), [1200.0, 1203.0])
    # A show that opens with a song: the marker line spans exactly the gap.
    spoken = speech(5) + [{"kind": "speech", "start": 60.0, "end": 61.0, "text": "Браво!"}]  # line 5 ends at 14.0
    silences = [(14.2, 16.0), (30.0, 30.5)]
    items = det.transcript_items(spoken, silences, (0.0, 61.0))
    assert items[5]["text"] == "[no speech for 46 s, including 1.8 s of silence]"
    assert det.locate(6, items, silences) == (pytest.approx(15.1), [14.0, 60.0])
    assert det.locate(7, items, silences) == (pytest.approx(15.1), [14.0, 60.0])   # the words after the song: same gap
    # Title music that begins under the last advert words: no gap to search, the cut is in the overlap.
    items = det.transcript_items(speech(2) + [sound(4.5, 20.0)], [], (0.0, 20.0))
    assert det.locate(3, items, []) == (pytest.approx(4.75), [4.5, 5.0])


def test_answers_are_validated_and_cleaned():
    good = det.parse_answer({"status": "starts_here", "program_first_line": 4, "title": "\x00Шоу\t  2",
                             "keywords": ["реалити", " Реалити ", "x" * 60, 7, "", "игра", "a", "b", "c", "d", "e", "f"]},
                            last_line=10)
    assert good["status"] == "starts_here" and good["line"] == 4 and good["title"] == "Шоу 2"
    assert good["keywords"] == ["реалити", "x" * 40, "игра", "a", "b", "c", "d", "e"]   # cleaned, deduplicated, at most 8
    running = det.parse_answer({"status": "already_running", "program_first_line": 3, "title": 7, "keywords": "none"}, last_line=10)
    assert running == {"status": "already_running", "line": None, "title": "", "keywords": []}   # a line is ignored
    later = det.parse_answer({"status": "not_started", "program_first_line": None, "title": "", "keywords": ["реклами"]}, 10)
    assert later["status"] == "not_started" and later["line"] is None
    for bad in ("nope", [], {"status": "starts_here", "program_first_line": 11}, {"status": "starts_here", "program_first_line": 0},
                {"status": "starts_here", "program_first_line": "4"}, {"status": "starts_here", "program_first_line": None},
                {"status": "maybe", "program_first_line": 4}, {"program_first_line": 4}):
        with pytest.raises(det._Retryable):
            det.parse_answer(bad, last_line=10)


def test_describe_builds_the_program_start_object():
    items = det.transcript_items(speech(4), [(5.1, 5.9)], (0.0, 11.0))
    found = det.describe({"status": "starts_here", "line": 3, "title": "Шоу", "keywords": ["игра"]}, items, [(5.1, 5.9)])
    assert found == {"found": True, "status": "found", "seconds": 5.5, "timestamp": "00:00:05.500", "title": "Шоу", "keywords": ["игра"]}
    for status in ("already_running", "not_started"):
        missing = det.describe({"status": status, "line": None, "title": "", "keywords": ["реклами"]}, items, [])
        assert missing == {"found": False, "status": status, "seconds": None, "timestamp": None, "title": "", "keywords": ["реклами"]}
    assert det.no_speech_result()["status"] == "no_speech"
    assert det.hms(0) == "00:00:00.000" and det.hms(3725.4567) == "01:02:05.457"


# ----- the Claude requests -----------------------------------------------------
def test_detect_sends_numbered_lines_and_settles_the_real_cost(tmp_path):
    def handler(request):
        assert request["model"] == DEFAULT_MODEL and request["thinking"] == {"type": "adaptive"}
        assert request["max_tokens"] == det.MAX_OUTPUT_TOKENS and request["service_tier"] == "standard_only"
        assert request["output_config"] == {"effort": "medium", "format": {"type": "json_schema", "schema": det.SCHEMA}}
        assert request["system"] == det.SYSTEM and len(det.SYSTEM) < 2600   # the prompt stays short on purpose
        assert set(det.SCHEMA["properties"]) == {"status", "program_first_line", "title", "keywords"}
        lines = request["messages"][0]["content"].splitlines()
        assert lines[0] == ("Lines 0:00 to 0:35 of one recording, lines 1 to 12: number [minutes:seconds] text. "
                            "The show was announced to start at 0:20; it often starts later.")
        assert lines[-1] == "12 [0:33] Реплика 12"
        return answer(7, input_tokens=3000, output_tokens=400)
    detector, client = make(tmp_path, handler)
    result = detect(detector, speech(12), window=(0.0, 35.0), anchor=20.0, detail={"pass": 1, "from_seconds": 0, "to_seconds": 35.0})
    assert result == {"found": True, "status": "found", "seconds": 17.5, "timestamp": "00:00:17.500",   # line 6 ends 17, line 7 starts 18
                      "title": "Шоу", "keywords": ["реалити", "игра"]}
    status = detector.ledger.status()
    # 3000 * $4/MTok + 400 * $20/MTok = $0.02, settled exactly; nothing stays reserved
    assert status["reserved_usd"] == 0 and status["charged_usd"] == pytest.approx(0.02, abs=1e-6)
    assert len(client.calls) == 1
    spending = detector.costs.summary()
    assert spending["requests"] == 1 and spending["total_usd"] == 0.02
    assert spending["purposes"]["detection"]["usd"] == 0.02 and spending["models"][DEFAULT_MODEL]["requests"] == 1
    record = detector.costs.media("test")["records"][0]   # the request is recorded with what it was for
    assert record["detail"] == {"pass": 1, "from_seconds": 0, "to_seconds": 35.0} and record["purpose"] == "detection"


def test_a_part_that_begins_later_in_the_recording_keeps_absolute_times(tmp_path):
    detector, client = make(tmp_path, lambda request: answer(2))
    result = detect(detector, speech(3, offset=1200.0), window=(1200.0, 1209.0), anchor=1200.0)
    lines = client.calls[0]["messages"][0]["content"].splitlines()
    assert lines[0].startswith("Lines 20:00 to 20:09 of one recording, lines 1 to 3")
    assert lines[2] == "1 [20:00] Реплика 1" and lines[3] == "2 [20:03] Реплика 2"
    assert result["seconds"] == 1202.5 and result["timestamp"] == "00:20:02.500"   # between 1202.0 and 1203.0


def test_the_other_statuses_come_back_without_a_time(tmp_path):
    detector, _ = make(tmp_path, lambda request: answer(status="already_running", title="Шоу"))
    assert detect(detector, speech(3)) == {"found": False, "status": "already_running", "seconds": None, "timestamp": None,
                                           "title": "Шоу", "keywords": ["реалити", "игра"]}
    detector, _ = make(tmp_path, lambda request: answer(status="not_started", title="", keywords=["реклами"]))
    assert detect(detector, speech(3))["status"] == "not_started"


def test_keywords_for_the_wanted_show_reach_claude_with_the_transcript(tmp_path):
    detector, client = make(tmp_path, lambda request: answer(2))
    assert detect(detector, speech(3), wanted="Игри на волята, реалити")["found"] is True
    assert detect(detector, speech(3))["found"] is True
    with_keywords, without = client.calls
    lines = with_keywords["messages"][0]["content"].splitlines()
    # The keywords follow the header, before the blank line and the numbered lines.
    assert lines[0].endswith("it often starts later.") and lines[1] == "Keywords for the show to find: Игри на волята, реалити"
    assert lines[2] == "" and lines[3] == "1 [0:00] Реплика 1"
    # The rules about the wanted show are only sent when there are keywords.
    assert with_keywords["system"] == f"{det.SYSTEM}\n\n{det.WANTED}" and "even if it is news" in det.WANTED
    assert without["system"] == det.SYSTEM and "Keywords" not in without["messages"][0]["content"]
    # Keywords are one clean line of text, whatever was sent; blank ones are no keywords.
    assert det.wanted_show("  Игри \n на\tволята\x00 ") == "Игри на волята"
    assert det.wanted_show("") is None and det.wanted_show(" \n ") is None and det.wanted_show(None) is None


def test_the_effort_level_follows_the_settings(tmp_path):
    detector, client = make(tmp_path, lambda request: answer(1), anthropic_effort="low")
    assert detect(detector, speech(3))["found"] is True
    assert client.calls[0]["output_config"]["effort"] == "low"


def test_the_model_and_its_rates_follow_the_settings(tmp_path):
    detector, client = make(tmp_path, lambda request: answer(1, model="claude-haiku-5-5", input_tokens=1000, output_tokens=200),
                            anthropic_model="claude-haiku-5-5")
    assert detector.model == "claude-haiku-5-5"
    assert (detector.input_rate, detector.output_rate) == (0.5, 2.5)   # reservations use the long-context tier
    assert detect(detector, speech(3))["seconds"] == 0.0
    assert client.calls[0]["model"] == "claude-haiku-5-5"
    # Settled at the conservative rates; the spending records price it at the tier that applied.
    assert detector.ledger.status()["charged_usd"] == pytest.approx((1000 * 0.5 + 200 * 2.5) / 1e6, abs=1e-6)
    assert detector.costs.summary()["total_usd"] == pytest.approx((1000 * 0.10 + 200 * 0.50) / 1e6, abs=1e-9)
    with pytest.raises(CostError, match="price list"):
        make(tmp_path, lambda request: answer(1), anthropic_model="claude-sonnet-4-6")


def test_bad_answers_are_retried_then_reported(tmp_path):
    attempts = []

    def flaky(request):
        attempts.append(1)
        if len(attempts) == 1:
            return api_error(anthropic.RateLimitError, 429)
        if len(attempts) == 2:
            return claude_json({"status": "starts_here", "program_first_line": 99, "title": "", "keywords": []})
        if len(attempts) == 3:
            return answer(1, stop_reason="max_tokens")
        return answer(1)
    detector, _ = make(tmp_path, flaky)
    attempts_allowed = det.MAX_ATTEMPTS
    det.MAX_ATTEMPTS = 4
    try:
        assert detect(detector, speech(3))["found"] is True
    finally:
        det.MAX_ATTEMPTS = attempts_allowed
    assert len(attempts) == 4

    detector, _ = make(tmp_path, lambda request: claude_json("nope"))
    with pytest.raises(DetectionError, match="no answer"):
        detect(detector, speech(3))
    assert detector.ledger.status()["reserved_usd"] == 0  # every attempt was settled


@pytest.mark.parametrize("make_error, message", [
    (lambda: api_error(anthropic.AuthenticationError, 401), "ANTHROPIC_API_KEY"),
    (lambda: api_error(anthropic.BadRequestError, 400), "HTTP 400"),
    (lambda: answer(1, model="claude-sonnet-5-5"), "unexpected model"),
    (lambda: answer(1, stop_reason="refusal"), "declined"),
])
def test_failures_become_detection_errors(tmp_path, make_error, message):
    detector, _ = make(tmp_path, lambda request: make_error())
    with pytest.raises(DetectionError, match=message):
        detect(detector, speech(3))


def test_server_errors_keep_their_reservation_until_the_retry_succeeds(tmp_path):
    attempts = []

    def handler(request):
        attempts.append(1)
        return api_error(anthropic.InternalServerError, 500) if len(attempts) == 1 else answer(2)
    detector, _ = make(tmp_path, handler)
    assert detect(detector, speech(3))["seconds"] == 2.5
    status = detector.ledger.status()
    # The failed attempt's outcome is unknown, so its worst case stays charged; the good one settled.
    assert status["reserved_usd"] == 0 and status["charged_usd"] > 0.05


def test_spending_cap_stops_the_request_before_it_is_sent(tmp_path):
    detector, client = make(tmp_path, lambda request: answer(1), budget=0.001)
    with pytest.raises(DetectionError, match="spending limit"):
        detect(detector, speech(50))
    assert client.calls == []


def test_unconfigured_or_speechless_transcripts(tmp_path):
    settings = Settings(data_dir=tmp_path)
    unconfigured = ProgramStartDetector(settings, client=None)
    assert not unconfigured.available
    with pytest.raises(DetectionError, match="not configured"):
        detect(unconfigured, speech(2))
    detector, client = make(tmp_path, lambda request: answer(1))
    nothing = detect(detector, [sound(0.0, 30.0)], window=(0.0, 30.0))
    assert nothing == {"found": False, "status": "no_speech", "seconds": None, "timestamp": None, "title": "", "keywords": []}
    assert client.calls == []
