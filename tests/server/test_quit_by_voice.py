""" "Ultron, quit" closes Ultron, and nothing else does."""

import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ultron import owner_lock
from ultron.server import ultron_brain as brain


@pytest.fixture(autouse=True)
def desktop(monkeypatch, tmp_path):
    monkeypatch.setattr(owner_lock, "KEY", tmp_path / "owner.key")
    monkeypatch.setitem(brain._QUIT, "at", 0.0)
    monkeypatch.setitem(brain._DESKTOP_SEEN, "at", time.time())


def hear(said):
    return brain._instant("quit-test", brain._fix_heard(said))


@pytest.mark.parametrize(
    "said",
    [
        "Haltron quit.",  # as Edge heard it
        "I am saying you quit, not other things.",
        "Ultron, quit",
        "Hey Ultron, please quit now.",
        "quit yourself",
        "Can you close yourself?",
        "Ultron shut yourself down",
        "turn off Ultron",
        "you can quit now",
        "Ultron band ho jao",
        "Ultron ko band karo",
        "khud ko band kar do",
        "अल्ट्रॉन बंद हो जाओ",
        "अपने आप को बंद कर दो",
    ],
)
def test_told_to_quit(said):
    assert "Shutting down" in (hear(said) or "")
    assert brain._QUIT["at"] > 0


@pytest.mark.parametrize(
    "said",
    [
        "quit",
        "shut down",
        "Ultron, shut down the PC",
        "quit Chrome",
        "Ultron, quit Chrome",
        "how do I quit you?",
        "did you quit?",
        "I quit my job",
        "light band karo",
        "should I quit smoking",
        "tell Rohit you quit",
    ],
)
def test_other_quits_are_not_ours(said):
    if brain._QUIT_ASKED.fullmatch(brain._fix_heard(said)):
        pytest.fail(f"{said!r} would close Ultron")


def test_without_the_desktop_app_it_says_so(monkeypatch):
    monkeypatch.setitem(brain._DESKTOP_SEEN, "at", 0.0)
    assert "can't close myself" in hear("Ultron, quit")
    assert brain._QUIT["at"] == 0


def test_only_the_owner_may_quit_when_locked():
    owner_lock.enable()
    owner_lock.owner_ok.set(False)
    assert "Owner lock is on" in hear("Ultron, quit")
    assert brain._QUIT["at"] == 0


def test_the_desktop_app_is_told(monkeypatch):
    monkeypatch.setitem(brain._DESKTOP_SEEN, "at", 0.0)
    app = FastAPI()
    app.include_router(brain.ultron_router)
    client = TestClient(app)
    h = {"origin": "http://localhost:5173", "host": "localhost"}

    def events(client_name):
        return client.get(
            "/v1/ultron/events", params={"client": client_name}, headers=h
        ).json()

    assert events("hud")["quit_at"] == 0
    assert "can't close myself" in hear("Ultron, quit")  # the window can't close it
    events("desktop")
    hear("Ultron, quit")
    assert events("desktop")["quit_at"] > 0
