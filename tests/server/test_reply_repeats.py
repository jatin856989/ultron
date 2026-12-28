"""What a reply said before a tool call isn't said again after it."""

import pytest

from ultron.server import ultron_brain as brain


def model(*rounds):
    """A fake _chat_stream: one round per call, each (pieces, tool calls)."""
    left = list(rounds)

    def stream(messages, *a, **k):
        pieces, calls = left.pop(0)
        yield from pieces
        return {"role": "assistant", "content": "".join(pieces), "tool_calls": calls}

    return stream


CALL = [{"id": "1", "function": {"name": "get_time", "arguments": "{}"}}]


@pytest.fixture
def say(monkeypatch):
    monkeypatch.setattr(brain, "_run_tool", lambda *a, **k: "ok")

    def run(*rounds, ask="tell me something about my day"):
        monkeypatch.setattr(brain, "_chat_stream", model(*rounds))
        said = [{"role": "user", "content": ask}]
        return "".join(brain.reply_stream("repeat-test", said))

    return run


def test_repeated_sentences_are_spoken_once(say):
    before = ["I can be quicker. ", "Close the apps you ", "don't use."]
    after = ["I can be quicker. Close the apps", " you don't use. ", "I closed two."]
    assert say((before, CALL), (after, [])) == (
        "I can be quicker. Close the apps you don't use. I closed two."
    )


def test_a_reply_that_only_repeats_adds_nothing(say):
    text = ["Your calendar is empty today."]
    assert say((text, CALL), (text, [])) == "Your calendar is empty today."


def test_new_words_all_come_through(say):
    out = say(
        (["Looking now."], CALL),
        (["Done. ", "It costs 23.50 now.\n", "- one\n- two"], CALL),
        (["Done. ", "That was all of it."], []),
    )
    assert out == (
        "Looking now. Done. It costs 23.50 now.\n- one\n- two Done. That was all of it."
    )


def test_a_round_may_repeat_itself(say):
    song = "We will rock you. We will rock you. "
    assert say(([song], [])) == song
    assert say((["Here it comes now."], CALL), ([song], [])) == (
        "Here it comes now. " + song
    )


def test_a_draft_is_always_read_in_full(say, monkeypatch):
    """The user approves what is read out: no sentence of it may go missing."""
    draft = "To Rohit: I am running late. Shall I send it?"

    def tool(conv, *a, **k):
        monkeypatch.setitem(brain._DRAFTS, conv, {"kind": "test"})
        return "Draft ready."

    monkeypatch.setattr(brain, "_run_tool", tool)
    monkeypatch.setattr(brain, "_announce", lambda d: draft)
    assert say((["I am running late. "], CALL)) == "I am running late.  " + draft
