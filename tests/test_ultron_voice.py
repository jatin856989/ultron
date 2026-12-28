"""Ultron's voice: quick to start, without redoing what it says often."""

import numpy as np
import pytest

from ultron import ultron_voice as v

SR = 24000


def test_trim_leaves_a_breath_around_the_words():
    words = np.full(SR, 0.5, np.float32)
    quiet = np.zeros(SR // 2, np.float32)
    out = v.trim(np.concatenate([quiet, words, quiet]), SR)
    assert len(out) / SR == pytest.approx(1.23, abs=0.01)
    assert len(v.trim(quiet, SR)) == len(quiet)  # nothing said: nothing to cut


def test_only_short_lines_are_kept(monkeypatch):
    made = []

    def synth(text, voice):
        made.append(text)
        return np.zeros(4, np.float32), SR

    monkeypatch.setattr(v, "_synth", synth)
    v._short.cache_clear()
    for text in ("Done.", "Done.", "long " * 20, "long " * 20):
        v.synth(text)
    v._short.cache_clear()
    assert made == ["Done.", "long " * 20, "long " * 20]


@pytest.fixture
def edge(monkeypatch):
    """Edge TTS, played by the test: the Hindi voice refuses Hindi in Latin letters."""
    from edge_tts.exceptions import NoAudioReceived

    asked = []

    def speak(text, voice):
        asked.append(voice)
        if voice == v.HINDI_VOICE and text.isascii():
            raise NoAudioReceived("No audio was received.")
        return v.wav_bytes(np.full(SR // 4, 0.5, np.float32), SR)

    monkeypatch.setattr(v, "_edge", speak)
    v._hinglish_refused.clear()
    yield asked
    v._hinglish_refused.clear()


def test_hinglish_is_still_spoken_when_the_hindi_voice_refuses(edge):
    for _ in range(2):
        audio, _ = v._synth("Haan sir, aapka kaam ho gaya hai.", None)
        assert len(audio)
    # It waits for the refusal once, not before every sentence.
    assert edge == [v.HINDI_VOICE, v.VOICE, v.VOICE]


def test_devanagari_keeps_the_hindi_voice(edge):
    v._hinglish_refused.set()
    v._synth("हाँ सर, आपका काम हो गया है।", None)
    assert edge == [v.HINDI_VOICE]


def test_the_villain_is_deeper_and_never_clips(monkeypatch):
    tone = (0.5 * np.sin(2 * np.pi * 220 * np.arange(SR) / SR)).astype(np.float32)

    def pitch(audio):
        return np.fft.rfft(audio).__abs__().argmax() * SR / len(audio)

    assert pitch(v.fx(tone, SR)) == pytest.approx(220, abs=3)
    monkeypatch.setattr(v, "VILLAIN", 1.5)
    out = v.fx(tone, SR)
    assert pitch(out) == pytest.approx(220 / 1.21, abs=3)
    assert out.dtype == np.float32 and np.abs(out).max() <= 0.901
