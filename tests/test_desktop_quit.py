"""Tests that intentional Quit Ultron flushes logs and exits cleanly with 0 (#173)."""

from __future__ import annotations

import sys
import types

import pytest

ultron_desktop = pytest.importorskip("ultron.ultron_desktop")


def _run_app(
    monkeypatch: pytest.MonkeyPatch,
    *,
    set_done_in_widget: bool,
) -> list[tuple]:
    events: list[tuple] = []

    class _FakeIcon:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def run_detached(self) -> None:
            pass

    class _FakeThread:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def start(self) -> None:
            pass

    class _FakeWidget:
        def __init__(self, app) -> None:
            self._app = app

        def run(self) -> None:
            if set_done_in_widget:
                self._app.done = True

    monkeypatch.setitem(sys.modules, "pystray", types.SimpleNamespace(Icon=_FakeIcon))
    monkeypatch.setattr(ultron_desktop.threading, "Thread", _FakeThread)
    monkeypatch.setattr(ultron_desktop, "Widget", _FakeWidget)
    monkeypatch.setattr(
        ultron_desktop.logging, "shutdown", lambda: events.append(("shutdown",))
    )
    monkeypatch.setattr(
        ultron_desktop.os, "_exit", lambda code: events.append(("exit", code))
    )

    app = object.__new__(ultron_desktop.UltronApp)
    app.done = False
    app._image = lambda _color: None
    app.menu = lambda: None
    app.run()
    return events


def test_quit_flushes_logs_and_exits_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _run_app(monkeypatch, set_done_in_widget=True) == [
        ("shutdown",),
        ("exit", 0),
    ]


def test_unexpected_widget_exit_does_not_force_exit_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _run_app(monkeypatch, set_done_in_widget=False) == []


def _speaking_app(monkeypatch, order, *, window: bool):
    """An app whose clock moves only while it waits; it speaks until second 4."""
    clock = {"now": 1000.0}
    monkeypatch.setattr(
        ultron_desktop,
        "time",
        types.SimpleNamespace(
            time=lambda: clock["now"],
            sleep=lambda s: clock.update(now=clock["now"] + s),
        ),
    )

    class Mouth:
        speaking = property(lambda self: clock["now"] < 1004)

        def stop(self):
            order.append(("quiet", round(clock["now"] - 1000)))

    monkeypatch.setattr(ultron_desktop, "close_hud", lambda: order.append("window"))
    monkeypatch.setattr(ultron_desktop, "stop_services", lambda: order.append("server"))
    app = object.__new__(ultron_desktop.UltronApp)
    app.hud_listening, app.mouth, app.done = window, Mouth(), False
    app.icon = types.SimpleNamespace(stop=lambda: order.append("icon"))
    return app


@pytest.mark.parametrize(("window", "waits"), [(False, 4), (True, 8)])
def test_told_to_quit_it_says_goodbye_first(monkeypatch, window, waits) -> None:
    order: list = []
    app = _speaking_app(monkeypatch, order, window=window)
    app._quit_when_said(1000.0)
    assert order == [("quiet", waits), "window", "server", "icon"] and app.done


def test_a_quit_from_before_this_start_is_ignored(monkeypatch) -> None:
    """The server remembers the last quit; only a newer one closes this copy."""

    class Stop(BaseException):
        pass

    answers = iter([{"quit_at": 50.0}, {"quit_at": 150.0}])
    quits = []

    class Client:
        def get(self, *a, **k):
            data = next(answers)
            return types.SimpleNamespace(json=lambda: data)

    monkeypatch.setattr(ultron_desktop.httpx, "Client", Client)
    monkeypatch.setattr(ultron_desktop, "float_hud", lambda on: None)
    monkeypatch.setattr(ultron_desktop.time, "sleep", lambda s: None)
    app = object.__new__(ultron_desktop.UltronApp)
    app.started, app.mode_checked = 100.0, ultron_desktop.time.time()
    app._quit_when_said = quits.append
    app._events()
    assert quits == [150.0]


def _watch(monkeypatch, exits, judged, on_trial):
    """watchdog() with children that exit with `exits`; the environment each one got."""
    envs, codes, verdicts = [], iter(exits), iter(judged)

    class Child:
        def __init__(self, cmd, env=None):
            envs.append((env or {}).get("ULTRON_UNDID"))
            self.code = next(codes)

        def wait(self):
            return self.code

    monkeypatch.setattr(ultron_desktop.subprocess, "Popen", Child)
    monkeypatch.setattr(ultron_desktop.time, "sleep", lambda s: None)
    trials = iter(on_trial)
    monkeypatch.setattr(ultron_desktop.self_undo, "on_trial", lambda: next(trials))
    monkeypatch.setattr(ultron_desktop.self_undo, "judge", lambda c: next(verdicts))
    ultron_desktop.watchdog()
    return envs


def test_the_watchdog_starts_again_without_a_change_that_broke_it(monkeypatch) -> None:
    # restarted by voice (3), the new code dies (4), the old code runs until Quit (0)
    envs = _watch(monkeypatch, [3, 4, 0], [True], ["", "abc", ""])
    assert envs == [None, None, "1"]


def test_the_watchdog_ends_with_quit(monkeypatch) -> None:
    assert _watch(monkeypatch, [0], [], [""]) == [None]
