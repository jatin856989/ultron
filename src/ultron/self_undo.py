"""Take back a change Ultron made to its own code, by voice or when it won't start.

A change that was just applied is on trial until Ultron has come up with it once.
The desktop app's watchdog was loaded before the change, so it still works when the new
code doesn't: it takes the change back and starts Ultron again. This file is off limits
for the coding agent and uses almost none of Ultron, so a bad change can't break it.
"""

from __future__ import annotations

import json
import logging
import subprocess
import time
from pathlib import Path

from ultron.core.paths import get_config_dir

log = logging.getLogger("ultron.undo")
REPO = Path(__file__).resolve().parents[2]
TRIAL = get_config_dir() / "self-dev" / "on-trial.json"
APPLIED = "Apply self-dev: "  # how the merge of such a change is titled
MAX_START_S = 300


def git(*args: str, cwd: Path | None = None) -> str:
    out = subprocess.run(
        ["git", *args],
        cwd=cwd or REPO,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if out.returncode:
        raise RuntimeError((out.stderr or out.stdout).strip()[:300])
    return out.stdout


def put_on_trial(merge: str) -> None:
    TRIAL.parent.mkdir(parents=True, exist_ok=True)
    TRIAL.write_text(json.dumps({"merge": merge, "at": time.time()}), encoding="utf-8")


def on_trial() -> str:
    """The merge commit that hasn't been started yet, or ''."""
    try:
        return str(json.loads(TRIAL.read_text(encoding="utf-8"))["merge"])
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def passed() -> None:
    """Ultron is up with the new code."""
    TRIAL.unlink(missing_ok=True)


def last_applied() -> str:
    """The newest change of its own that is still in the code, or ''."""
    merges = git("log", "--merges", "-F", f"--grep={APPLIED}", "--format=%H").split()
    for sha in merges:
        if not git("log", "-F", f"--grep=This reverts commit {sha}", "--format=%H"):
            return sha
    return ""


def take_back(merge: str) -> str:
    """Undo that merge with a new commit. Returns the title of what was undone; raises
    RuntimeError, with the code as it was, when git can't."""
    title = git("log", "-1", "--format=%s", merge).strip().removeprefix(APPLIED)
    try:
        git("revert", "-m", "1", "--no-edit", merge)
    except RuntimeError:
        try:
            git("revert", "--abort")
        except RuntimeError:
            pass  # it refused before it started: nothing to clean up
        raise
    return title


def judge(proc: subprocess.Popen, max_s: float = MAX_START_S) -> bool:
    """Watch a start that has a change on trial. True when the change was taken back
    (and `proc` is gone), so Ultron must be started again."""
    merge, end = on_trial(), time.time() + max_s
    while on_trial() and proc.poll() is None and time.time() < end:
        time.sleep(0.5)
    if not on_trial() or proc.poll() == 0:  # it came up, or the user quit it
        return False
    log.error("Ultron didn't start with its own change %s: taking it back", merge[:9])
    try:
        take_back(merge)
    except RuntimeError as exc:
        log.error("Couldn't take it back: %s", exc)
        return False
    finally:
        passed()  # judged once, never in a loop
    if proc.poll() is None:
        subprocess.run(
            ["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True
        )
    return True
