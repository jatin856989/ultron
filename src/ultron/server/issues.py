"""Faults Ultron notices in its own code, so "fix yourself" knows what to fix.

Kept: which tool, what kind of error, which line of Ultron's code, and the user's own
words. Never the error's message or the tool's data: those can carry text from a web
page or a mail, and this becomes a task for the agent that edits Ultron's code.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from ultron.core.paths import get_config_dir

SRC = Path(__file__).resolve().parents[2]  # src/
FILE = get_config_dir() / "self-dev" / "issues.json"
KEEP, MAX_AGE_S = 20, 7 * 86400
# A lost connection, a wrong password or a refused request is not a bug in the code.
OWN_FAULTS = (
    ArithmeticError,
    AssertionError,
    AttributeError,
    ImportError,
    LookupError,
    NameError,
    NotImplementedError,
    RecursionError,
    TypeError,
    UnicodeError,
)


def _read() -> list[dict[str, Any]]:
    try:
        rows = json.loads(FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    fresh = time.time() - MAX_AGE_S
    return [r for r in rows if isinstance(r, dict) and r.get("at", 0) > fresh]


def _write(rows: list[dict[str, Any]]) -> None:
    FILE.parent.mkdir(parents=True, exist_ok=True)
    FILE.write_text(json.dumps(rows[-KEEP:], ensure_ascii=False), encoding="utf-8")


def _where(exc: BaseException) -> str:
    """The deepest line of Ultron's own code the error passed through."""
    found, tb = "", exc.__traceback__
    while tb is not None:
        code = tb.tb_frame.f_code
        try:
            path = Path(code.co_filename).resolve().relative_to(SRC)
            found = f"src/{path.as_posix()}:{tb.tb_lineno} in {code.co_name}"
        except ValueError:
            pass  # a library's frame
        tb = tb.tb_next
    return found


def note(tool: str, exc: BaseException, said: str) -> dict[str, Any] | None:
    """Remember a failure if it looks like a bug in Ultron: the record, or None."""
    if not isinstance(exc, OWN_FAULTS) or not (where := _where(exc)):
        return None
    rows = _read()
    same = [r for r in rows if r["where"] == where and r["error"] == type(exc).__name__]
    row = {
        "tool": tool,
        "error": type(exc).__name__,
        "where": where,
        "said": " ".join((said or "").split())[:200],
        "times": 1 + sum(r.get("times", 1) for r in same),
        "at": time.time(),
    }
    _write([r for r in rows if r not in same] + [row])
    return row


def latest(within_s: float = MAX_AGE_S) -> dict[str, Any] | None:
    rows = _read()
    return rows[-1] if rows and time.time() - rows[-1]["at"] < within_s else None


def drop(row: dict[str, Any]) -> None:
    """A repair of it has started. If that doesn't help, it is noted again."""
    _write([r for r in _read() if r["where"] != row["where"]])


def task(row: dict[str, Any]) -> str:
    """The failure as a request for the coding agent."""
    said = f', after the user said: "{row["said"]}"' if row.get("said") else ""
    times = f" ({row['times']} times)" if row.get("times", 1) > 1 else ""
    return (
        f"Fix a bug in Ultron. Its tool {row['tool']} failed with {row['error']} at "
        f"{row['where']}{times}{said}. Find the cause, fix it there, and add a test "
        "that fails without the fix."
    )
