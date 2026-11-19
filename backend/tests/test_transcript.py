"""Scribe words -> the utterances and sounds Claude reads."""
import pytest

from app import transcript
from fakes import scribe


def word(text, start, end, speaker="s1", kind="word"):
    return {"type": kind, "text": text, "start": start, "end": end, "speaker_id": speaker}


def test_words_and_tagged_sounds_are_parsed_and_sorted():
    response = {"words": [
        word("Две", 1.0, 1.4), {"type": "spacing", "text": " ", "start": 0.5, "end": 0.6},
        word("Едно", 0.0, 0.4), word("(Music)", 5.0, 9.0, kind="audio_event"), word("  ", 2.0, 2.1),
        "not a word", word("\x07Три", 2.0, 2.3),
    ]}
    words, events = transcript.parse(response)
    assert [w["text"] for w in words] == ["Едно", "Две", "Три"]
    assert events == [{"start": 5.0, "end": 9.0, "text": "music"}]
    for bad in ({"words": [word("x", -1.0, 0.5)]}, {"words": [word("x", 2.0, 1.0)]}, {"words": [word("x", "soon", 1.0)]},
                {"words": "none"}, ["not", "a", "dict"]):
        with pytest.raises(ValueError):
            transcript.parse(bad)


def test_utterances_split_at_pauses_speakers_sentences_and_length():
    words = [
        word("Здравейте,", 0.0, 0.5), word("как", 0.6, 0.8), word("сте?", 0.9, 1.3),      # sentence ends after 1.3 s
        word("Добре.", 1.4, 1.7),                                                          # new utterance (sentence end)
        word("Супер", 2.6, 3.0),                                                           # pause of 0.9 s
        word("Да", 3.1, 3.3, speaker="s2"),                                                # another speaker
        *[word(f"дума{i}", 3.4 + i * 0.5, 3.6 + i * 0.5, speaker="s3") for i in range(16)],   # a third one, running past 7 s
    ]
    items = transcript.utterances(words)
    assert [i["text"] for i in items[:4]] == ["Здравейте, как сте?", "Добре.", "Супер", "Да"]
    assert items[0] == {"kind": "speech", "start": 0.0, "end": 1.3, "text": "Здравейте, как сте?", "speaker": "s1"}
    assert items[3]["speaker"] == "s2"
    long_run = items[4:]
    assert len(long_run) >= 2 and all(i["end"] - i["start"] <= transcript.MAX_SECONDS + 0.001 for i in long_run)
    assert " ".join(i["text"] for i in long_run) == " ".join(f"дума{i}" for i in range(16))
    # Very long sentences are cut by length, never by inventing times.
    many = [word("дума", i * 0.1, i * 0.1 + 0.05) for i in range(60)]
    assert all(len(i["text"]) <= transcript.MAX_CHARS for i in transcript.utterances(many))
    assert transcript.utterances([]) == []


def test_segments_interleave_sounds_with_speech_in_time_order():
    response = scribe()
    response["words"] += [{"type": "audio_event", "text": "(applause)", "start": 1.0, "end": 1.5},
                          {"type": "audio_event", "text": "music", "start": 5.0, "end": 20.0}]
    items = transcript.segments(response)
    assert [(i["kind"], i["start"]) for i in items] == [("speech", 0.0), ("sound", 1.0), ("speech", 2.0), ("sound", 5.0)]
    assert items[1]["text"] == "applause" and items[3]["text"] == "music"
    assert transcript.speech_seconds(items) == 2.5
    assert transcript.segments({"words": []}) == []
