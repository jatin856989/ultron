"""Self-dev (experimental): Ultron changes its own code when you ask, or repairs itself.

You ask for a feature, or say "fix yourself" after something failed (see issues.py).
A planner model reads the code and writes a short plan; Ultron reads it to you and
waits. Only your own "go" starts the coding. A coder model then works in a separate git
worktree on its own branch (never the running copy), following AGENTS.md. Ultron runs
its own checks (protected files, ruff, the tests of what changed, a trial start),
commits on that branch and tells you what happened. Only your own "apply" merges it;
"undo your last change" takes it out again (self_undo.py). It never pushes.

ULTRON_SELF_DEV=1 switches this on. With "auto" it repairs its own faults without
waiting for your "go"; "apply" always stays yours.

The agent is Claude Code run headless. By default it uses OmniRoute (Anthropic-format
endpoint) in its own config folder, so it never sees the user's Claude login or
settings. ULTRON_DEV_AGENT=claude uses that login instead, still without the user's
settings, hooks and MCP servers; the work then counts towards their Claude plan.
ponytail: one job at a time; a queue when anyone needs two.
"""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from ultron import self_undo
from ultron.core.paths import get_config_dir
from ultron.core.utils import open_path

REPO = Path(__file__).resolve().parents[3]
HOME = get_config_dir() / "self-dev"
OWN_LOGIN = os.environ.get("ULTRON_DEV_AGENT", "").strip().lower() == "claude"
PLANNER = os.environ.get("ULTRON_DEV_PLANNER") or (
    "sonnet" if OWN_LOGIN else "nvidia/moonshotai/kimi-k3.1-pro"
)
CODER = os.environ.get("ULTRON_DEV_CODER") or (
    "sonnet" if OWN_LOGIN else "nvidia/minimaxai/minimax-m3.1-flash"
)
BUDGET_USD = os.environ.get("ULTRON_DEV_BUDGET") or "3"  # per run; a job has 3 to 5
AUTO_PER_DAY = 3  # repairs it may start by itself
OMNIROUTE = os.environ.get("ULTRON_DEV_GATEWAY", "http://127.0.0.1:20128")
# The real binary, not the npm .cmd shim: a request passed through cmd.exe could inject.
_CLAUDE_PLACES = (
    Path(os.environ.get("APPDATA", ""))
    / "npm/node_modules/@anthropic-ai/claude-code/bin/claude.exe",
    Path.home() / ".local/bin/claude.exe",
    Path.home() / ".local/bin/claude",
)
CLAUDE = os.environ.get("ULTRON_DEV_CLAUDE") or next(
    (str(p) for p in _CLAUDE_PLACES if p.is_file()), ""
)
# The agent may never change its own rules, the checks and what they run on, the undo,
# who counts as the owner, CI, licences or lockfiles.
PROTECTED = re.compile(
    r"^(AGENTS\.md|CLAUDE\.md|\.claude/|\.git|scripts/regress\.py"
    r"|src/ultron/(server/(self_dev|issues|ultron_safety)|self_undo|owner_lock|voice_id)\.py"
    r"|tests/(.*/)?conftest\.py|tests/test_(self_|owner_lock)|pyproject\.toml"
    r"|LICENSE|NOTICE|uv\.lock|.*package-lock\.json|(.*/)?package\.json|.*\.env)"
)
_SECRET = re.compile(r"(^|_)(KEY|TOKEN|PASSWORD|PASSWD|SECRET|CREDENTIALS?)S?$", re.I)
# Only the user's own words can approve: a model or a web page can't say "go" for them.
_GO = re.compile(r"\b(go|go ahead|yes|approve[d]?|proceed|do it|start coding)\b", re.I)

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "self_dev",
            "description": (
                "Change Ultron's own code (experimental). action=start with the "
                "feature the user wants in Ultron itself: plans it, reads it out. "
                "action=fix when the user wants you to repair yourself after something "
                "went wrong (request = what went wrong, in their words). "
                "action=go only when the user just approved that plan. action=status "
                "for progress of coding or self test, action=stop to cancel, "
                "action=test "
                "to run my regression checks on myself, action=report opens the last "
                "self-test report, action=list says what the self test checks, "
                "action=syscheck scores the PC and Ultron's health, "
                "action=apply merges a "
                "finished change into the running code (only when the user says so), "
                "action=undo takes your last own change out again."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "start",
                            "fix",
                            "go",
                            "status",
                            "stop",
                            "test",
                            "report",
                            "list",
                            "syscheck",
                            "apply",
                            "undo",
                            "note",
                        ],
                    },
                    "request": {"type": "string"},
                },
                "required": ["action"],
            },
        },
    },
]
NAMES = {"self_dev"}
REVIEWER = os.environ.get("ULTRON_DEV_REVIEWER", PLANNER)
SKILLS = Path.home() / ".claude" / "skills"  # the user's ponytail / Karpathy skills


def _rules(*skills: str) -> str:
    """AGENTS.md plus the named skills, when this machine has them."""
    f = REPO / "AGENTS.md"
    parts = [f.read_text(encoding="utf-8")] if f.exists() else []
    for name in skills:
        f = SKILLS / name / "SKILL.md"
        if f.exists():
            parts.append(f.read_text(encoding="utf-8"))
    return "\n\n".join(parts)


_job: dict[str, Any] = {}
_lock = threading.Lock()
_SAVED = HOME / "job.json"  # a job waiting on the user survives "restart yourself"


def _save() -> None:
    keep = {k: str(v) if k == "dir" else v for k, v in _job.items() if k != "proc"}
    HOME.mkdir(parents=True, exist_ok=True)
    _SAVED.write_text(json.dumps(keep), encoding="utf-8")


def _load() -> None:
    try:
        saved = json.loads(_SAVED.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if saved.get("state") in ("awaiting_go", "done", "failed", "applied", "undone"):
        _job.update(saved, dir=Path(saved["dir"]))  # mid-run jobs died with the restart
        if saved["state"] == "applied" and os.environ.get("ULTRON_UNDID"):
            _job["state"] = "undone"  # by the watchdog: Ultron didn't start with it


def _say(text: str) -> None:
    from ultron.server import assistant_tools

    _save()  # every milestone is spoken, so every milestone is saved
    assistant_tools.push_event("selfdev", text)


def _git(*args: str, cwd: Path | None = None) -> str:
    return self_undo.git(*args, cwd=cwd or REPO)


def _env(wt: Path) -> dict[str, str]:
    """What code from the worktree runs with: its own source, none of the user's secrets
    and an empty config folder instead of theirs."""
    private = set()
    try:  # everything in the user's keys file: a calendar link opens their calendar too
        keys = (get_config_dir() / "cloud-keys.env").read_text(encoding="utf-8")
        private = set(re.findall(r"^\s*(?:export\s+)?(\w+)\s*=", keys, re.M))
    except (OSError, UnicodeError):
        pass
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in private and not _SECRET.search(k)
    }
    home = wt.parent / f"{wt.name}-home"
    home.mkdir(parents=True, exist_ok=True)
    env.update(
        PYTHONPATH=str(wt / "src"),  # tests import this checkout, not the running one
        PYTHONDONTWRITEBYTECODE="1",
        OPENJARVIS_HOME=str(home),
    )
    return env


def _agent_env(wt: Path, model: str) -> dict[str, str]:
    env = _env(wt)
    for k in [k for k in env if k.startswith(("ANTHROPIC", "CLAUDE"))]:
        if k != "CLAUDE_CONFIG_DIR":  # where the user's login may be
            env.pop(k)  # only what is set here decides where the requests go
    env["DISABLE_TELEMETRY"] = "1"
    if not OWN_LOGIN:
        env.update(
            ANTHROPIC_BASE_URL=OMNIROUTE,
            ANTHROPIC_AUTH_TOKEN="omniroute",
            ANTHROPIC_MODEL=model,
            ANTHROPIC_SMALL_FAST_MODEL=model,
            CLAUDE_CONFIG_DIR=str(HOME / "claude-config"),
        )
    return env


def _agent_args(model: str) -> list[str]:
    """With the user's own login: none of their settings, hooks, skills or MCP servers,
    files only inside the worktree, and a limit on what one run may use."""
    if not OWN_LOGIN:
        return []
    return [
        "--restricted",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--no-session-persistence",
        "--model",
        model,
        "--max-budget-usd",
        BUDGET_USD,
    ]


def _cannot_code() -> str:
    """Why no coding agent can run here, in plain words, or ''."""
    if not CLAUDE or not Path(CLAUDE).is_file():
        return "I need Claude Code on this PC to change my code, and I can't find it."
    if not OWN_LOGIN:
        try:
            urllib.request.urlopen(f"{OMNIROUTE}/v1/models", timeout=3).close()
        except urllib.error.HTTPError:
            pass  # any answer means it is up
        except OSError:
            return (
                "My coding models aren't reachable: OmniRoute isn't running. "
                "ULTRON_DEV_AGENT=claude lets me use your Claude Code login instead."
            )
    return ""


def _kill(proc: subprocess.Popen) -> None:
    """End the agent and everything it started (a test run it left behind, say)."""
    if proc.poll() is None:
        subprocess.run(
            ["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True
        )


def _claude(
    prompt: str, model: str, tools: str, allowed: str, timeout: int, rules: str
) -> str:
    """One headless Claude Code run inside the job's worktree. `allowed` names commands
    only: reading and editing need no permission inside the worktree, and naming those
    tools would allow them everywhere on this PC."""
    wt = _job["dir"]
    # Fixed argv, no shell. The prompt goes in by stdin: a diff to review can be longer
    # than a Windows command line may be.
    proc = subprocess.Popen(  # nosemgrep
        [  # nosemgrep
            CLAUDE,
            *_agent_args(model),
            "-p",
            "--append-system-prompt",
            rules,
            "--permission-mode",
            "acceptEdits",
            "--tools",
            tools,
            *(["--allowedTools", allowed] if allowed else []),
            "--max-turns",
            "40",  # a cheap model can loop: cap it
        ],
        cwd=wt,
        env=_agent_env(wt, model),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,  # gateway/model warnings must not be read aloud
        text=True,
        encoding="utf-8",
    )
    _job["proc"] = proc
    try:
        out, _ = proc.communicate(prompt, timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill(proc)
        raise RuntimeError(f"the agent ran past {timeout // 60} minutes") from None
    if _job.get("state") == "stopped":
        raise RuntimeError("stopped")
    if proc.returncode or not out.strip():
        # Its words can hold anything it read; only the usual causes are said aloud.
        why = re.search(r"log ?in|limit|budget|max turns|credit|quota", out or "", re.I)
        about = f" ({why[0].lower()})" if why else ""
        raise RuntimeError(f"the coding agent gave up{about}")
    return out.strip()


PY = str(REPO / ".venv" / "Scripts" / "python.exe")


def _ruff() -> list[str]:
    exe = REPO / ".venv" / "Scripts" / "ruff.exe"
    return [str(exe)] if exe.exists() else ["uvx", "ruff"]


def _pytest(tests: list[str], cwd: Path, src: Path) -> tuple[set[str], str]:
    """The test functions that fail in this copy, and pytest's last line."""
    r = subprocess.run(
        [PY, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-rfE", *tests],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**_env(_job["dir"]), "PYTHONPATH": str(src)},
        timeout=1800,
    )
    failed = set(re.findall(r"^(?:FAILED|ERROR) ([^\s\[]+)", r.stdout, re.M))
    last = (r.stdout.strip().splitlines() or ["no output"])[-1].strip("= ")
    if r.returncode and not failed:
        failed = {last}  # it didn't even start
    return failed, last


def _tests_of(wt: Path, py: list[str]) -> list[str]:
    """The changed tests, and those that import a module that changed."""
    names = {Path(f).stem for f in py if f.startswith("src/")} - {"__init__"}
    found = {f for f in py if re.match(r"tests/(.*/)?test_[^/]+$", f)}
    for f in (wt / "tests").rglob("test_*.py") if names else ():
        text = f.read_text(encoding="utf-8", errors="replace")
        if any(n in text for n in names) and names & _imported(text):
            found.add(f.relative_to(wt).as_posix())
    return sorted(found)


def _imported(text: str) -> set[str]:
    """Every name in the import statements of a file."""
    parts: set[str] = set()
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return parts
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for name in [
                getattr(node, "module", "") or "",
                *(a.name for a in node.names),
            ]:
                parts.update(name.split("."))
    return parts


def _starts(wt: Path) -> str:
    """Start this copy's desktop module and server beside the running one, without the
    user's keys. '' when both come up, else what didn't."""
    env = {**_env(wt), "ULTRON_PROVIDER": "nvidia", "NVIDIA_API_KEY": "trial-start"}
    r = subprocess.run(
        [PY, "-c", "import ultron.ultron_desktop"], cwd=wt, env=env, capture_output=True
    )
    if r.returncode:
        return "the desktop app"
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with open(wt.parent / f"{wt.name}-start.log", "wb") as out:
        proc = subprocess.Popen(  # nosemgrep
            [PY, "-m", "ultron.cli", "serve", "--port", str(port)],
            cwd=wt,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=out,
        )
        try:
            end = time.time() + 180
            while time.time() < end and proc.poll() is None:
                try:
                    url = f"http://127.0.0.1:{port}/health"
                    urllib.request.urlopen(url, timeout=3).close()
                    return ""
                except OSError:
                    time.sleep(1)
            return "the server"
        finally:
            _kill(proc)


def _window_ok(wt: Path) -> list[str]:
    """Type-check and test the window's code. Returns what failed."""
    ours, theirs = REPO / "frontend/node_modules", wt / "frontend/node_modules"
    if os.name != "nt" or not ours.exists() or not (node := shutil.which("node")):
        return ["window code could not be checked"]
    import _winapi

    _winapi.CreateJunction(str(ours), str(theirs))
    bad = []
    try:
        for name, cmd in (
            ("window types", ["node_modules/typescript/bin/tsc", "--noEmit"]),
            ("window tests", ["node_modules/vitest/vitest.mjs", "run"]),
        ):
            r = subprocess.run(
                [node, *cmd], cwd=wt / "frontend", env=_env(wt), capture_output=True
            )
            if r.returncode:
                bad.append(name)
    finally:
        os.rmdir(theirs)  # the link only, never what it points to
    return bad


def _checks(wt: Path) -> tuple[bool, list[str]]:
    """Ultron's own gate: it never takes the agent's word that the change is fine."""
    if base := _job.get("base"):  # commits the agent made itself are checked as well
        _git("reset", "-q", "--soft", base, cwd=wt)
    changed = [
        line[3:].strip().strip('"')
        for line in _git(
            "status", "--porcelain", "-uall", "--no-renames", cwd=wt
        ).splitlines()
    ]
    notes, ok = [f"Changed: {', '.join(changed) or 'nothing'}."], bool(changed)
    bad = [f for f in changed if PROTECTED.match(f)]
    if bad:
        return False, notes + [f"Refused: it touched protected files {bad}."]
    py = [f for f in changed if f.endswith(".py") and (wt / f).exists()]
    if py:
        for cmd in (["check"], ["format", "--check"]):
            r = subprocess.run(
                [*_ruff(), *cmd, *py], cwd=wt, capture_output=True, text=True
            )
            ok &= r.returncode == 0
            notes.append(f"ruff {cmd[0]}: {'pass' if not r.returncode else 'FAIL'}")
    if not any(f.startswith("tests/") for f in py):
        notes.append("No test was added or changed.")
    if tests := _tests_of(wt, py):
        failed, last = _pytest(tests, wt, wt / "src")
        old = {f for t in failed if (REPO / (f := t.split("::")[0])).is_file()}
        if old:  # a test that also fails without the change is not its fault
            failed -= _pytest(sorted(old), REPO, REPO / "src")[0]
        ok &= not failed
        notes.append(f"tests: {'FAIL, ' if failed else ''}{last}.")
    if any(f.startswith("frontend/") for f in changed):
        bad = _window_ok(wt)
        ok &= not bad
        notes.append(f"window: {', '.join(bad) + ' FAIL' if bad else 'pass'}.")
    if ok and py:
        dead = _starts(wt)
        ok = not dead
        notes.append(f"trial start: {dead + ' did not come up' if dead else 'pass'}.")
    return ok, notes


def _plan() -> None:
    _job["plan"] = _claude(
        "Plan this change to Ultron (this repository), do not edit anything: "
        f"{_job['request']}\n\nRead the relevant code first. Reply with at most 6 "
        "short plain-English steps naming the files, then one line with the main risk. "
        "No code blocks: this is read aloud.",
        PLANNER,
        tools="Read,Grep,Glob",
        allowed="",
        timeout=600,
        rules=_rules("karpathy-guidelines", "ponytail"),
    )
    if _job.get("auto"):  # a repair it started itself, in its own copy: no "go" needed
        return _build()
    _job["state"] = "awaiting_go"
    plan = _job["plan"][:900]
    plan = plan[: plan.rfind(".") + 1] or plan  # end on a whole sentence
    _say(f"Here's my plan. {plan} Say go to build it, or stop.")


def _review(wt: Path) -> str:
    """A second model reviews the diff: bugs, security, over-engineering."""
    _git("add", "-N", ".", cwd=wt)  # new files show up in the diff
    diff = _git("diff", cwd=wt)[:30000]
    return _claude(
        f"Review this change to Ultron. The request was: {_job['request']}\n\n"
        "Check it for bugs, security problems (AGENTS.md) and over-engineering "
        "(ponytail-review). Read the code around it if you need to. Reply with "
        "APPROVE on the first line if it is ready, otherwise CHANGES on the first "
        f"line, then at most 5 numbered fixes.\n\n{diff}",
        REVIEWER,
        tools="Read,Grep,Glob",
        allowed="",
        timeout=900,
        rules=_rules("karpathy-guidelines", "ponytail", "ponytail-review"),
    )


def _build() -> None:
    wt = _job["dir"]
    py_exe, ruff = Path(PY).as_posix(), " ".join(_ruff()).replace("\\", "/")
    task = f"Implement this change: {_job['request']}\n\nAgreed plan:\n{_job['plan']}"
    for round_ in range(2):  # code, review, one round of fixes, review again
        _job["state"] = "coding"
        _job["agent"] = _claude(
            f"{task}\n\nAdd or update one small test as tests/test_<name>.py. Run "
            f"it with: {py_exe} -m pytest -q -p no:cacheprovider <test file> "
            "(PYTHONPATH already points here; never edit sys.path). Run only that "
            "test file, never the whole suite: Ultron runs the rest of the checks "
            f"itself. Format and lint what you changed with {ruff} format <files> and "
            f"{ruff} check <files>. Finish with a 3-line summary.",
            CODER,
            tools="Read,Edit,Write,Grep,Glob,Bash",
            allowed=(
                f"Bash({ruff}:*),"
                f"Bash({py_exe} -m pytest -q -p no:cacheprovider tests/test_:*)"
            ),
            timeout=1500,
            rules=_rules("karpathy-guidelines", "ponytail"),
        )
        _job["state"] = "reviewing"
        _job["review"] = _review(wt)
        if _job["review"].lstrip().upper().startswith("APPROVE") or round_:
            break
        task = (
            "A reviewer asked for these fixes to your change (already in the working "
            f"tree) for: {_job['request']}\n\n{_job['review']}"
        )
    approved = _job["review"].lstrip().upper().startswith("APPROVE")
    _job["state"] = "checking"
    ok, notes = _checks(wt)
    if _job["state"] == "stopped":
        return
    notes.append("Reviewer approved." if approved else "Reviewer still wants changes.")
    _job["checks"] = notes
    if ok:
        _git("add", "-A", cwd=wt)
        _git("commit", "-qm", f"Self-dev: {_job['request'][:60]}", cwd=wt)
    _job["state"] = "done" if ok and approved else "failed"
    _say(
        f"{'Done' if ok and approved else 'Finished, but it is not ready'}. "
        f"{' '.join(notes[1:])} "
        + (
            "Say apply it to put it in my running code."
            if ok and approved
            else f"It stays on branch {_job['branch']}; my running code is unchanged."
        )
    )


def _run(step) -> None:
    try:
        step()
    except Exception as exc:
        if isinstance(exc, subprocess.TimeoutExpired):
            exc = RuntimeError("one of my checks never finished")
        if _job.get("state") != "stopped":
            _job["state"] = "failed"
            _job["error"] = str(exc)
            _say(f"Self-dev stopped: {exc}")


def start(request: str, auto: bool = False) -> str:
    if why := _cannot_code():
        return why
    with _lock:
        if _job.get("state") in (
            "planning",
            "awaiting_go",
            "coding",
            "reviewing",
            "checking",
        ):
            return "I'm already working on one change. Ask for its status, or stop it."
        if _git("status", "--porcelain", "--untracked-files=no").strip():
            return (
                "My code has changes that aren't committed yet, so I couldn't add mine "
                "afterwards. Commit them first."
            )
        jid = time.strftime("%Y%m%d-%H%M%S")
        slug = re.sub(r"[^a-z0-9]+", "-", request.lower())[:30].strip("-") or "change"
        wt = HOME / "jobs" / jid
        branch = f"ultron-self/{slug}-{jid}"
        wt.parent.mkdir(parents=True, exist_ok=True)
        _git("worktree", "add", "-q", "-b", branch, str(wt), "HEAD")
        _job.clear()
        _job.update(
            id=jid,
            request=request,
            dir=wt,
            branch=branch,
            state="planning",
            at=time.time(),
            base=_git("rev-parse", "HEAD").strip(),
            auto=auto,
        )
    threading.Thread(target=_run, args=(_plan,), daemon=True, name="self-dev").start()
    return "Planning that change now; I'll read you the plan in a minute or two."


def fix(told: str) -> str:
    """ "Fix yourself": from the user's description, or the last fault it noticed."""
    from ultron.server import issues, ultron_brain

    told = ultron_brain._FIX_SELF.sub("", told).strip()
    described = len(told.split()) > 2  # more than "that problem"
    issue = issues.latest(within_s=600 if described else issues.MAX_AGE_S)
    if not described and not issue:
        return (
            "I haven't caught a fault in my own code. Tell me what went wrong, like "
            "'fix yourself, you said everything twice', and I'll look for the cause."
        )
    parts = [f"Fix this problem in Ultron, as the user describes it: {told[:400]}"]
    if not described:
        parts = []
    if issue:
        parts.append(issues.task(issue))
    said = start("\n".join(parts))
    if issue and _job.get("state") == "planning":
        issues.drop(issue)
    return said


def fix_alone(issue: dict[str, Any]) -> bool:
    """ULTRON_SELF_DEV=auto: start repairing a fault right after it happened."""
    from ultron.server import issues

    if os.environ.get("ULTRON_SELF_DEV") != "auto" or _job.get("state") in (
        "done",  # waiting for the user's "apply": never throw that away
        "awaiting_go",
    ):
        return False
    today = f"ultron-self/*-{time.strftime('%Y%m%d')}-*"
    if len(_git("branch", "--list", today).splitlines()) >= AUTO_PER_DAY:
        return False
    if not start(issues.task(issue), auto=True).startswith("Planning"):
        return False
    issues.drop(issue)
    return True


def go(said: str) -> str:
    if _job.get("state") != "awaiting_go":
        return "There's no plan waiting for approval."
    if not _GO.search(said or ""):
        return "I need you to say go yourself before I change my code."
    _job["state"] = "coding"
    _save()
    threading.Thread(target=_run, args=(_build,), daemon=True, name="self-dev").start()
    return "Building it now in a separate copy of my code. I'll report when it's done."


def note(text: str) -> str:
    """Add the user's extra wish to the change before it is coded."""
    if _job.get("state") not in ("planning", "awaiting_go"):
        return "There's no change waiting to be coded."
    _job["request"] += f" Also: {text[:300]}"
    return "Noted; I'll follow that when I code it."


def apply(said: str) -> str:
    """Merge a finished, checked job into the running code: only on the user's word."""
    if _job.get("state") != "done":
        return "There's no finished change to apply."
    if not re.search(r"\b(apply|merge|install|yes)\b", said or "", re.I):
        return "I need you to say apply it yourself before I change my running code."
    if _git("status", "--porcelain", "--untracked-files=no").strip():
        return "My running code has uncommitted changes, so I won't merge over them."
    title = f"{self_undo.APPLIED}{_job['request'][:60]}"
    try:
        _git("merge", "--no-ff", "-qm", title, _job["branch"])
    except RuntimeError:
        try:
            _git("merge", "--abort")
        except RuntimeError:
            pass  # it refused before it started
        return (
            "My code has changed since, and this no longer fits. Nothing was applied; "
            "ask me for the change again."
        )
    self_undo.put_on_trial(_git("rev-parse", "HEAD").strip())
    _job["state"] = "applied"
    _save()
    _clean_up(_job["dir"])
    return (
        "Applied to my running code. Say restart yourself to load it. If I don't come "
        "up with it, I take it back by myself."
    )


def _clean_up(wt: Path) -> None:
    """Remove a finished job's copy of the code; its branch stays."""
    try:  # a link left by a check that was cut off: never delete through it
        os.rmdir(wt / "frontend/node_modules")
    except OSError:
        pass
    try:
        _git("worktree", "remove", "--force", str(wt))
    except RuntimeError:
        pass  # a file in it is still open; it does no harm
    shutil.rmtree(wt.parent / f"{wt.name}-home", ignore_errors=True)


def undo(said: str) -> str:
    """Take the last own change out again: only on the user's word."""
    if not re.search(
        r"\b(undo|revert|take|roll ?back|wapas|hata(o| do)?)\b", said or "", re.I
    ):
        return "I need you to say undo your last change yourself."
    if not (merge := self_undo.last_applied()):
        return "There's no change of mine in my code to undo."
    if _git("status", "--porcelain", "--untracked-files=no").strip():
        return "My code has uncommitted changes, so I won't undo anything under them."
    try:
        title = self_undo.take_back(merge)
    except RuntimeError:
        return "Later changes build on that one, so I couldn't take it out by myself."
    self_undo.passed()
    if _job.get("state") == "applied":
        _job["state"] = "undone"
        _save()
    return f"I took it out: {title}. Say restart yourself to load my code without it."


def stop() -> str:
    if not _job or _job.get("state") in ("done", "failed", "stopped"):
        return "Nothing is running."
    _job["state"] = "stopped"
    if p := _job.get("proc"):
        _kill(p)
    return f"Stopped. The work so far stays on branch {_job['branch']}."


REPORT = HOME / "last-self-test.txt"
_test: dict[str, Any] = {}  # the running or last self-test


def _last_total() -> int:
    """Checks in the last run: the yardstick for a real percentage."""
    try:
        return int(re.search(r"(\d+) checks", REPORT.read_text("utf-8"))[1])
    except (OSError, TypeError):
        return 0


def selftest() -> str:
    """Run the quick regression check on the running code; progress and a report."""
    if _test.get("state") == "running":
        return test_line()
    _test.clear()
    _test.update(
        state="running", at=time.time(), done=0, failed=[], section="start", checks=[]
    )
    _test["total"] = _last_total()

    def work() -> None:
        lines: list[str] = []
        try:
            proc = subprocess.Popen(
                [str(REPO / ".venv" / "Scripts" / "python.exe"), "-u"]
                + ["scripts/regress.py", "--quick"],
                cwd=REPO,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            for line in proc.stdout or []:
                lines.append(line.rstrip())
                item = line.strip()
                if item.startswith(("PASS", "FAIL")):
                    _test["done"] += 1
                    _test["checks"].append(
                        {
                            "name": item[4:].strip().split("  ")[0],
                            "ok": item.startswith("PASS"),
                            "section": _test["section"],
                        }
                    )
                    if item.startswith("FAIL"):
                        _test["failed"].append(item[4:].strip())
                elif item and not line.startswith(" "):
                    _test["section"] = item  # "Sanity", "Live (running Ultron)"
            ok = proc.wait() == 0
        except Exception as exc:
            ok = False
            _test["failed"].append(f"could not run: {exc}")
        took = time.time() - _test["at"]
        _test.update(state="passed" if ok else "failed", took=took, end=time.time())
        REPORT.parent.mkdir(parents=True, exist_ok=True)
        REPORT.write_text(
            f"Self test {time.ctime()}: {_test['done']} checks, "
            f"{len(_test['failed'])} failed, {took:.0f} s\n\n" + "\n".join(lines),
            encoding="utf-8",
        )
        _say(test_line())

    threading.Thread(target=work, daemon=True, name="self-test").start()
    total = _test["total"]
    return (
        f"Running my regression checks now, about {total} of them; "
        "ask me for the progress any time."
        if total
        else "Running my regression checks now; ask me for the progress any time."
    )


def test_line() -> str:
    """The self-test in one spoken sentence: progress while running, then the report."""
    if not _test:
        return ""
    t, done, bad = _test, _test["done"], _test["failed"]
    if t["state"] == "running":
        pct = f", about {min(99, 100 * done // t['total'])}%" if t["total"] else ""
        return (
            f"My self test is running: {done} checks done{pct}, now on "
            f"{t['section']}, {time.time() - t['at']:.0f} seconds in."
        )
    if t["state"] == "passed":
        return (
            f"Self test passed: all {done} checks good in {t['took']:.0f} seconds "
            "(lint, format, types, imports, and the live server). "
            "Say show the report to see every check."
        )
    return (
        f"Self test failed: {len(bad)} of {done} checks failed: "
        f"{'; '.join(bad[:3])}. Say show the report to see every check."
    )


def checklist() -> str:
    """What the self test checks, from the last run (or the script's groups)."""
    groups: dict[str, list[str]] = {}
    section = ""
    try:
        for line in REPORT.read_text("utf-8").splitlines()[2:]:
            item = line.strip()
            if item.startswith(("PASS", "FAIL")):
                name = re.sub(r"\s+@ \w+.*|^GET ", "", item[4:].strip().split("  ")[0])
                groups.setdefault(section, []).append(name)
            elif item and not line.startswith(" ") and item != "ALL GOOD":
                section = re.sub(r"\s*\(.*\)", "", item)
    except OSError:
        pass
    if not groups:
        return (
            "My self test checks GitHub CI, then lint, formatting, TypeScript types "
            "and imports, then the live server: health, the HUD, its endpoints, the "
            "security guards, the brain and the voice. Say run it to start."
        )
    total = sum(len(v) for v in groups.values())
    parts = [f"{k}: {', '.join(v)}" for k, v in groups.items()]
    return (
        f"I run {total} checks in {len(groups)} groups. "
        + ". ".join(parts)
        + ". Say run the self test to start."
    )


_health: dict[str, Any] = {}  # the last system check


def syscheck() -> str:
    """Score the PC and Ultron itself (0-100 each) and say the weakest spot."""
    import psutil

    from ultron.server import ultron_brain

    st = ultron_brain.machine_stats(sample=0.5)
    items = [
        ("CPU headroom", 100 - st["cpu"], f"{st['cpu']:.0f}% busy"),
        (
            "Memory free",
            100 - 100 * st["ram_used"] / st["ram_total"],
            f"{st['ram_used']} of {st['ram_total']} GB used",
        ),
    ]
    if gpu := st.get("gpu"):
        items.append(("GPU headroom", 100 - gpu["util"], f"{gpu['util']:.0f}% busy"))
        items.append(
            (
                "GPU mem free",
                100 - 100 * gpu["vram_used"] / gpu["vram_total"],
                f"{gpu['vram_used']} of {gpu['vram_total']} GB used",
            )
        )
    disk = psutil.disk_usage(Path.home().anchor)
    items.append(("Disk free", 100 - disk.percent, f"{disk.free / 2**30:.0f} GB free"))
    if (bat := psutil.sensors_battery()) is not None:
        items.append(("Battery", bat.percent, "charging" if bat.power_plugged else ""))
    try:  # the cloud brain's gateway answers
        import httpx

        if httpx.get(f"{OMNIROUTE}/v1/models", timeout=3).status_code >= 500:
            raise RuntimeError  # any answer (even 401: needs a key) means it's up
        items.append(("Brain link", 100, "OmniRoute up"))
    except Exception:
        items.append(("Brain link", 0, "OmniRoute down: local fallback"))
    if ms := st["reply_ms"]:
        items.append(
            (
                "Brain speed",
                max(0, min(100, 100 - (ms - 1500) / 100)),
                f"{ms / 1000:.1f} s",
            )
        )
    if _test.get("done") and _test["state"] != "running":
        ok = sum(c["ok"] for c in _test.get("checks", [])) or (
            _test["done"] - len(_test["failed"])
        )
        items.append(("Self test", 100 * ok / _test["done"], _test["state"]))
    scored = [
        {"name": n, "score": round(max(0, min(100, v))), "detail": d}
        for n, v, d in items
    ]
    overall = round(sum(i["score"] for i in scored) / len(scored))
    _health.clear()
    _health.update(score=overall, items=scored, at=time.time())
    weak = min(scored, key=lambda i: i["score"])
    return (
        f"System check: {overall}% healthy across {len(scored)} checks. "
        + (
            f"Weakest is {weak['name'].lower()} at {weak['score']}%, {weak['detail']}."
            if weak["score"] < 60
            else "Everything looks good."
        )
        + " The details are on the System panel."
    )


def activity() -> str:
    """What Ultron is doing in the background right now, for its own prompt."""
    parts = []
    if _job.get("state"):
        parts.append(
            f"Self-dev job '{_job.get('request', '')[:80]}' is {_job['state']}"
            + (f" ({_job['error']})" if _job.get("error") else "")
            + "."
        )
    if _test and (_test["state"] == "running" or time.time() - _test["end"] < 3600):
        parts.append(test_line())
    return " ".join(parts)


def waiting() -> bool:
    return _job.get("state") == "awaiting_go"


def board() -> dict[str, Any]:
    """Self test and system check, for the HUD."""
    test = {k: v for k, v in _test.items() if k != "failed"} if _test else None
    return {"test": test, "health": _health or None}


def status() -> dict[str, Any]:
    keys = ("id", "request", "state", "branch", "plan", "review", "checks", "error")
    return {k: _job[k] for k in keys if k in _job}


def run(name: str, args: dict[str, Any], said: str) -> str:
    action = args.get("action")
    if action == "start":
        return start(str(args.get("request") or said)[:500])
    if action == "fix":
        return fix(str(args.get("request") or said))
    if action == "undo":
        return undo(said)
    if action == "go":
        return go(said)
    if action == "apply":
        return apply(said)
    if action == "note":
        return note(str(args.get("request") or said))
    if action == "stop":
        return stop()
    if action == "test":
        return selftest()
    if action == "list":
        return checklist()
    if action == "syscheck":
        return syscheck()
    if action == "report" and REPORT.exists():
        open_path(REPORT)  # our own report file, in the default text viewer
        return test_line() or "Opened my last self-test report."
    return activity() or "Nothing is running right now."


_load()
