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
    """Edge TTS, played by the test: the Hindi voice refuses text with Latin letters."""
    from edge_tts.exceptions import NoAudioReceived

    asked = []

    def speak(text, voice, pitch=v.PITCH):
        asked.append(voice)
        if voice == v.HINDI_VOICE and any(c.isascii() and c.isalpha() for c in text):
            raise NoAudioReceived("No audio was received.")
        return v.wav_bytes(np.full(SR // 4, 0.5, np.float32), SR)

    monkeypatch.setattr(v, "_edge", speak)
    for refused in (v._hinglish_refused, v._mixed_refused):
        monkeypatch.setattr(refused, "_flag", False)
    yield asked


def test_hinglish_is_still_spoken_when_the_hindi_voice_refuses(edge):
    for _ in range(2):
        audio, _ = v._synth("Haan sir, aapka kaam ho gaya hai.", None)
        assert len(audio)
    # It waits for the refusal once, not before every sentence.
    assert edge == [v.HINDI_VOICE, v.VOICE, v.VOICE]


def test_devanagari_keeps_the_hindi_voice(edge):
    v._hinglish_refused.set()
    v._mixed_refused.set()
    v._synth("हाँ सर, आपका काम हो गया है।", None)
    assert edge == [v.HINDI_VOICE]


def test_hindi_with_an_english_word_gets_a_voice_that_reads_both(edge):
    for _ in range(2):
        audio, _ = v._synth("Rohit को WhatsApp पर बता दिया है।", None)
        assert len(audio)
    assert edge == [v.HINDI_VOICE, v.SPARE_HINDI_VOICE, v.SPARE_HINDI_VOICE]
    assert not v._hinglish_refused.is_set()


def test_a_lost_connection_does_not_change_the_voice(monkeypatch):
    def offline(text, voice, pitch=v.PITCH):
        raise TimeoutError

    monkeypatch.setattr(v, "_edge", offline)
    with pytest.raises(TimeoutError):
        v._synth("Rohit को WhatsApp पर बता दिया है।", None)
    assert not v._mixed_refused.is_set()


def test_the_villain_is_deeper_and_never_clips(monkeypatch):
    tone = (0.5 * np.sin(2 * np.pi * 220 * np.arange(SR) / SR)).astype(np.float32)

    def pitch(audio):
        return np.fft.rfft(audio).__abs__().argmax() * SR / len(audio)

    assert pitch(v.fx(tone, SR)) == pytest.approx(220, abs=3)
    monkeypatch.setattr(v, "VILLAIN", 1.5)
    out = v.fx(tone, SR)
    assert pitch(out) == pytest.approx(220 / 1.21, abs=3)
    assert out.dtype == np.float32 and np.abs(out).max() <= 0.901
