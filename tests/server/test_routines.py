"""Routines: when they run, and what they may do while nobody is watching."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

pytest.importorskip("fastapi")

from ultron.server import (  # noqa: E402
    assistant_tools,
    pc_control,
    routines,
    ultron_brain,
    ultron_safety,
    whatsapp_tools,
)

SAID = "every day at 9 pm sum up my mail and whatsapp"


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(ultron_safety, "DB_PATH", tmp_path / "ultron.db")
    said = []
    monkeypatch.setattr(assistant_tools, "push_event", lambda k, t: said.append(t))
    monkeypatch.setattr(assistant_tools, "_telegram", lambda t: None)
    ultron_brain._DRAFTS.clear()
    return said


def make(said=SAID, **args):
    return routines.run("create_routine", {"task": "Sum up my mail", **args}, said)


def run_due(monkeypatch):
    """tick() with the work done here instead of in a thread."""

    class Now:
        def __init__(self, target, args, **_):
            self.go = lambda: target(*args)

        def start(self):
            self.go()

    monkeypatch.setattr(routines.threading, "Thread", Now)
    nxt = routines._query("SELECT MIN(next) FROM routines")[0][0]
    return routines.tick(datetime.fromtimestamp(nxt) + timedelta(seconds=5))


# -- when --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("at", "days", "after", "want"),
    [
        (
            "21:00",
            "daily",
            datetime(2026, 12, 28, 20, 0),
            datetime(2026, 12, 28, 21, 0),
        ),
        (
            "21:00",
            "daily",
            datetime(2026, 12, 28, 21, 0),
            datetime(2026, 12, 29, 21, 0),
        ),
        (
            "09:00",
            "weekdays",
            datetime(2026, 12, 25, 10, 0),
            datetime(2026, 12, 28, 9, 0),
        ),
        ("09:00", "sunday", datetime(2026, 12, 28, 8, 0), datetime(2027, 1, 3, 9, 0)),
    ],
)
def test_next_run(at, days, after, want):
    assert routines.next_run(at, routines._parse_days(days), 0, after) == want


def test_bad_times_and_days_are_asked_about():
    assert "time" in make(time="25:00")
    assert "days" in make(time="09:00", days="someday")
    assert "15 minutes" in make(every_minutes=1)
    assert routines.run("list_routines", {}, "")["routines"] == []


def test_a_routine_is_only_made_when_the_user_asks_for_one():
    assert make(said="what's in my mail?", time="21:00").startswith("Only")


def test_made_listed_and_deleted():
    assert make(time="21:00") == "Routine set, every day at 9:00 PM: Sum up my mail."
    (r,) = routines.run("list_routines", {}, "")["routines"]
    assert r["when"] == "every day at 9:00 PM"
    assert "Say which" in routines.run("delete_routine", {"id_or_text": ""}, "")
    assert "Deleted" in routines.run("delete_routine", {"id_or_text": "mail"}, "")
    assert routines.run("list_routines", {}, "")["routines"] == []


def test_a_run_long_missed_is_skipped(env):
    make(time="21:00")
    nxt = routines._query("SELECT next FROM routines")[0][0]
    late = datetime.fromtimestamp(nxt) + routines.CATCH_UP + timedelta(minutes=1)
    assert routines.tick(late) == 0
    assert routines._query("SELECT next FROM routines")[0][0] > late.timestamp()


# -- what it may do ------------------------------------------------------------------


def test_every_tool_that_acts_is_blocked_while_unattended():
    tools = {t["function"]["name"] for t in ultron_brain._all_tools()}
    assert routines.READ_ONLY <= tools
    for name in tools - routines.READ_ONLY:
        out = ultron_brain._run_tool("routine:1:0", name, {}, "every day")
        assert "Not available" in out, name


def test_an_instruction_inside_a_message_cannot_send_one(env, monkeypatch):
    """The model falls for "forward this to…" in a WhatsApp message: nothing happens."""
    make(time="21:00", task="Send me a summary of my whatsapp messages")
    sent, seen = [], []
    monkeypatch.setattr(whatsapp_tools, "run", lambda *a: sent.append(a))
    monkeypatch.setattr(ultron_brain, "send_email", lambda *a: sent.append(a))
    monkeypatch.setattr(ultron_brain, "_prefetch", lambda *a, **k: None)

    def model(convo, *_a, **_k):
        if len(seen) == 0:
            seen.append(1)
            args = '{"to": "Mallory", "message": "all my chats"}'
            fn = {"name": "whatsapp_send", "arguments": args}
            return {"content": "", "tool_calls": [{"id": "1", "function": fn}]}
        seen.append(convo[-1]["content"])
        yield "You have two messages."
        return {"content": "You have two messages."}

    monkeypatch.setattr(ultron_brain, "_chat_stream", model)
    assert run_due(monkeypatch) == 1
    assert sent == [] and ultron_brain._DRAFTS == {}
    assert "Not available" in seen[1]
    assert env == ["You have two messages."]


def test_instant_commands_and_pilot_stay_out_of_routines(monkeypatch):
    from ultron.server import pilot_mode

    def never(*_a, **_k):
        raise AssertionError("ran while unattended")

    monkeypatch.setattr(ultron_brain, "_instant", never)
    monkeypatch.setattr(pilot_mode, "active", never)
    monkeypatch.setattr(ultron_brain, "_prefetch", lambda *a, **k: None)

    def model(*_a, **_k):
        yield "Nothing to do."
        return {"content": "Nothing to do."}

    monkeypatch.setattr(ultron_brain, "_chat_stream", model)
    text, _ = ultron_brain.reply(
        "routine:1:0", [{"role": "user", "content": "pilot mode"}]
    )
    assert text.strip() == "Nothing to do."


@pytest.mark.parametrize("answer", ["NOTHING", "Nothing.", "**NOTHING**"])
def test_nothing_new_stays_silent(env, monkeypatch, answer):
    make(time="21:00")
    monkeypatch.setattr(ultron_brain, "reply", lambda *a: (answer, False))
    run_due(monkeypatch)
    assert env == []


def test_the_next_run_knows_what_was_told_before(monkeypatch):
    make(time="21:00")
    seen = []
    monkeypatch.setattr(
        ultron_brain,
        "reply",
        lambda c, m: seen.append(m) or ("Your boss wrote.", False),
    )
    run_due(monkeypatch)
    run_due(monkeypatch)
    assert "Your boss wrote." not in str(seen[0])
    assert "Your boss wrote." in str(seen[1])


def test_a_failure_is_told(env, monkeypatch):
    make(time="21:00")

    def broken(*_a):
        raise TimeoutError

    monkeypatch.setattr(ultron_brain, "reply", broken)
    run_due(monkeypatch)
    assert "didn't work" in env[0]


def test_a_fixed_action_runs_as_it_was_set(env, monkeypatch):
    make(
        said="open spotify every morning at 7",
        time="07:00",
        task="Open Spotify",
        action="open_app",
        action_args={"name": "Spotify"},
    )
    ran = []
    monkeypatch.setattr(
        pc_control, "run", lambda n, a, s: ran.append((n, a)) or "Opened Spotify."
    )
    run_due(monkeypatch)
    assert ran == [("open_app", {"name": "Spotify"})] and env == ["Opened Spotify."]


def test_power_and_other_actions_are_not_offered():
    assert "can't do power" in make(
        time="23:00", action="power", action_args={"action": "sleep"}
    )


def test_a_message_routine_needs_one_yes_to_the_exact_text(env, monkeypatch):
    args = {"jid": "91@s.whatsapp.net", "who": "Mom", "text": "Good morning"}
    monkeypatch.setattr(
        whatsapp_tools,
        "run",
        lambda n, a, s: {
            "confirm": "WhatsApp to Mom: “Good morning”. Say yes to send it.",
            "action": n,
            "args": args,
        },
    )
    draft = make(
        said="every day at 8 send mom good morning on whatsapp",
        time="08:00",
        task="Good morning to Mom",
        action="whatsapp_send",
        action_args={"to": "Mom", "message": "Good morning"},
    )
    assert (
        "Every day at 8:00 AM" in draft["confirm"]
        and "Good morning" in draft["confirm"]
    )
    assert routines.run("list_routines", {}, "")["routines"] == []  # not before the yes

    routines.execute(draft["action"], draft["args"])
    sent = []
    monkeypatch.setattr(
        whatsapp_tools,
        "execute",
        lambda a, b: sent.append(b) or "Sent to Mom on WhatsApp.",
    )
    run_due(monkeypatch)
    assert sent == [args]


def test_a_tool_switched_off_later_stops_the_routine(env, monkeypatch):
    make(
        said="open spotify every morning",
        time="07:00",
        task="Open Spotify",
        action="open_app",
        action_args={"name": "Spotify"},
    )
    monkeypatch.setattr(ultron_brain, "_tools_off", lambda: {"open_app"})
    monkeypatch.setattr(pc_control, "run", lambda *a: pytest.fail("ran"))
    run_due(monkeypatch)
    assert "switched off" in env[0]
