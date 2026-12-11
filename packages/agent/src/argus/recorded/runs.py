"""Recorded runs on our own apps: the files, the apps they need, and recording and checking them."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from argus_contracts.artifacts import RunArtifactLayout

from argus.config import PROJECT_ROOT, settings

from .tape import FORMAT, Mode, Tape, register_run_tape, release_run_tape

#: Written to a run's folder when its model answers come from a file.
MARKER = "recorded_run.json"
#: Settings that change which tests run, and so which findings need a review.
_RUN_SETTINGS = ("browser", "playbook_max_cases", "playbook_max_targets_per_check", "allow_destructive")
#: The code whose changes can make a recording out of date.
_PROMPT_SOURCES = ("spec/parser.py", "spec/binder.py", "agents/explorer_prompts.py", "agents/red_team_prompt.py")
_KEY = re.compile(r"\b(?:gsk_|sk-|nvapi-)[A-Za-z0-9_-]{8,}|\bBearer\s+\S{8,}")


class RecordedRunError(RuntimeError):
    """A recorded run cannot start, or a recording cannot be saved. The message says what to do."""


def replay_dir() -> Path:
    return Path(os.getenv("ARGUS_REPLAY_DIR") or PROJECT_ROOT / "fixtures" / "replays")


@dataclass(frozen=True)
class App:
    name: str
    title: str
    url: str
    spec: str
    #: Script that serves it; empty for an app that is not in this repository.
    script: str = ""
    bugs: str = ""
    #: How to start an app that has no script.
    command: str = ""

    @property
    def start_command(self) -> str:
        return self.command or f"argus replay serve {self.name}"

    @property
    def local_origin(self) -> str:
        # "localhost" tries IPv6 first, which takes 2 s to fail on Windows.
        return f"http://127.0.0.1:{urlsplit(self.url).port}"


def load_apps() -> dict[str, App]:
    data = json.loads((PROJECT_ROOT / "fixtures" / "replays" / "apps.json").read_text(encoding="utf-8"))
    return {name: App(name=name, **fields) for name, fields in data["apps"].items()}


def get_app(name: str) -> App:
    apps = load_apps()
    if name not in apps:
        raise RecordedRunError(f"Unknown app {name!r}. Choose one of: {', '.join(apps)}.")
    return apps[name]


# ------------------------------------------------------------------------------- files


def tape_path(name: str) -> Path:
    return replay_dir() / f"{name}.json"


def load_tape(name: str, mode: Mode = "play", *, speed: float = 1.0) -> Tape:
    path = tape_path(name)
    if not path.is_file():
        raise RecordedRunError(f"There is no recording of {name}. Make one with: argus replay record {name}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.pop("format", None) != FORMAT:
        raise RecordedRunError(f"{path.name} has an older format. Record it again: argus replay record {name}")
    calls = data.pop("calls")
    return Tape(header=data, calls=calls, mode=mode, speed=speed)


def save_tape(name: str, tape: Tape) -> Path:
    text = json.dumps(tape.to_json(), indent=1, ensure_ascii=False) + "\n"
    assert_no_secrets(text)
    path = tape_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(text, encoding="utf-8", newline="\n")
    temporary.replace(path)
    return path


def assert_no_secrets(text: str) -> None:
    from argus.models import ModelSettings
    from argus.safety.budget import CredentialStore

    models = ModelSettings.from_env()
    keys = {route.api_key for tier in models.routes for route in models.pool(tier)}
    secrets = {value for value in keys | set(CredentialStore.from_env().values()) if len(value) >= 6}
    if _KEY.search(text) or any(json.dumps(secret)[1:-1] in text for secret in secrets):
        raise RecordedRunError("The recording contains an API key or credential, so it was not saved.")


def _hash(paths: list[Path]) -> str:
    digest = hashlib.sha256()
    for path in sorted(paths):
        digest.update(path.name.encode())
        digest.update(path.read_bytes().replace(b"\r\n", b"\n"))
    return digest.hexdigest()[:16]


def fingerprint(app: App) -> dict[str, str]:
    """Hashes of what a recording depends on."""
    source = Path(__file__).resolve().parents[1]
    folder = (PROJECT_ROOT / app.script).parent
    return {
        "app": _hash([path for path in folder.iterdir() if path.suffix in {".py", ".html", ".js", ".css"}])
        if app.script and folder.is_dir() else "",
        "prompts": _hash([source / name for name in _PROMPT_SOURCES]),
        "checks": _hash(list((source / "spec" / "checks").glob("*.py"))),
    }


def out_of_date(app: App, header: dict[str, Any]) -> list[str]:
    """What has changed since the recording. It may still play without a missing answer."""
    now = fingerprint(app)
    names = {"app": "the app", "prompts": "a model prompt", "checks": "the playbook checks"}
    changed = [names[key] for key, value in header["fingerprint"].items() if now.get(key) != value]
    if header["spec"] != app.spec:
        changed.append("the app description")
    changed += [f"the setting {name}" for name, value in header["settings"].items() if getattr(settings, name) != value]
    return changed


# -------------------------------------------------------------------------------- apps


def app_bugs(app: App) -> list[str] | None:
    """The planted bugs a running app has on ([] when it does not say); None when it is not running."""
    try:
        with httpx.Client(trust_env=False, timeout=3) as client:
            response = client.get(app.local_origin + ("/api/health" if app.script else "/"))
            response.raise_for_status()
            return list(response.json().get("bugs", [])) if app.script else []
    except (httpx.HTTPError, ValueError, AttributeError):
        return None


def start_problem(app: App, header: dict[str, Any]) -> str:
    """Why a recorded run cannot start now, or ""."""
    running = app_bugs(app)
    if running is None:
        return f"{app.title} isn't running on port {urlsplit(app.url).port}."
    if sorted(running) != sorted(header["bugs_on"]):
        return f"{app.title} is running with different planted bugs than the recording. Stop it and start it again."
    return ""


def reset_app(app: App) -> None:
    """Put the app's data back as it was when the recording started."""
    if app.script:
        with httpx.Client(trust_env=False, timeout=5) as client:
            client.post(app.local_origin + "/__test/reset")  # an app with no data answers 4xx or 501


@contextmanager
def serve_app(app: App) -> Iterator[subprocess.Popen[bytes] | None]:
    """Start an app with its planted bugs and stop it afterwards."""
    running = app_bugs(app)
    if not app.script:
        if running is None:
            raise RecordedRunError(f"Start {app.title} first: {app.start_command}")
        yield None
        return
    port = urlsplit(app.url).port
    if running is not None:
        raise RecordedRunError(f"Something is already running on port {port}. Stop it first.")
    environment = {**os.environ, "PORT": str(port), "BUGS": app.bugs}
    script = PROJECT_ROOT / app.script
    process = subprocess.Popen([sys.executable, str(script)], cwd=script.parent, env=environment,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 20
        while app_bugs(app) is None:
            if process.poll() is not None or time.monotonic() > deadline:
                raise RecordedRunError(f"{app.title} did not start on port {port}.")
            time.sleep(0.2)
        yield process
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()


# -------------------------------------------------------------------------------- runs


@contextmanager
def use_tape(run_id: str, tape: Tape, app: App, layout: RunArtifactLayout) -> Iterator[None]:
    """Give one run its model answers from ``tape``, starting from the app's clean data."""

    def mark() -> None:
        (layout.run_dir / MARKER).write_text(json.dumps({
            "name": app.name, "recorded_at": tape.header["recorded_at"], "missing": tape.missing,
        }, indent=1) + "\n", encoding="utf-8")

    reset_app(app)
    if tape.playing:
        tape.on_missing = mark
        mark()
    register_run_tape(run_id, tape)
    try:
        yield
    finally:
        release_run_tape(run_id)


def recorded_marker(run_dir: Path) -> dict[str, Any] | None:
    """What a run's folder says about its recording; None for a run that used real models."""
    try:
        return json.loads((run_dir / MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def run_with_tape(app: App, tape: Tape, output: Path) -> dict[str, Any]:
    """One full run on an app that is already running; returns what ``run_supervisor`` does."""
    from argus.graph.build import run_supervisor
    from argus.supervisor.live_components import build_live_components

    run_id = uuid4().hex
    layout = RunArtifactLayout(output / "runs", run_id).initialize()
    with use_tape(run_id, tape, app, layout):
        components = build_live_components(run_id=run_id, target_url=app.url, layout=layout)
        return run_supervisor(components, target_url=app.url, spec_description=app.spec,
                              output_dir=output, run_id=run_id)


def _new_header(app: App) -> dict[str, Any]:
    from argus.models import TIERS, ModelSettings

    models = ModelSettings.from_env()
    routes = {tier: models.routes[tier] for tier in TIERS if models.routes[tier].configured}
    if "cheap" not in routes:
        raise RecordedRunError("Recording asks the real models, and no model is configured. Set the model keys first.")
    return {
        "app": app.name, "title": app.title, "target_url": app.url, "spec": app.spec,
        "recorded_at": datetime.now(UTC).isoformat(timespec="seconds"), "commit": _commit(), "seconds": 0.0,
        "bugs_on": app_bugs(app) or [], "bugs_reported": [],
        "models": {tier: {"provider": route.provider, "model": route.model} for tier, route in routes.items()},
        "explorer_tier": models.explorer_tier, "max_tokens": models.max_tokens_per_run,
        "settings": {name: getattr(settings, name) for name in _RUN_SETTINGS},
        "fingerprint": fingerprint(app),
    }


def _commit() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=PROJECT_ROOT, capture_output=True,
                              text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def reported_bugs(state: Any) -> list[dict[str, str]]:
    return [{"id": report.id, "title": report.title} for report in state.bugs_found]


def record(name: str, output: Path, *, missing_only: bool = False) -> tuple[Path, Tape]:
    """Do one real run and save its model answers. ``missing_only`` asks only what is not recorded."""
    app = get_app(name)
    with serve_app(app):
        header = _new_header(app)
        if missing_only:
            tape = load_tape(name, "extend")
            # Waiting is skipped for known answers, so this run's own time is not a live run's.
            header["seconds"] = tape.header["seconds"]
            tape.header = header
        else:
            tape = Tape(header=header, mode="record")
        try:
            state = run_with_tape(app, tape, output)["state"]
        except (RuntimeError, ValueError) as exc:
            raise RecordedRunError(f"The run failed, so nothing was saved: {exc} Try recording again.") from exc
    if not state.complete:
        raise RecordedRunError(f"The run stopped early ({state.metrics.get('budget_reason', 'budget reached')}), "
                               "so nothing was saved. Raise the budget and record again.")
    if not missing_only:
        header["seconds"] = state.metrics["run_seconds"]
    header["bugs_reported"] = reported_bugs(state)
    return save_tape(name, tape), tape


@dataclass
class CheckResult:
    name: str
    missing: list[str] = field(default_factory=list)
    unused: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    lost_bugs: list[str] = field(default_factory=list)
    new_bugs: list[str] = field(default_factory=list)
    near_matches: int = 0
    seconds: float = 0.0


def check(name: str, *, speed: float = 0.0, output: Path | None = None) -> CheckResult:
    """Play a recording and compare the run with it."""
    app, tape = get_app(name), load_tape(name, speed=speed)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as scratch, serve_app(app):
        if problem := start_problem(app, tape.header):
            # A bug planted after the recording is on now; play anyway and see what it needs.
            tape.missing.extend([problem] if app_bugs(app) is None else [])
        state = run_with_tape(app, tape, output or Path(scratch))["state"]
    before = {bug["id"]: bug["title"] for bug in tape.header["bugs_reported"]}
    now = {bug["id"]: bug["title"] for bug in reported_bugs(state)}
    return CheckResult(
        name=name, missing=list(tape.missing), unused=tape.unused(), changed=out_of_date(app, tape.header),
        lost_bugs=[title for key, title in before.items() if key not in now],
        new_bugs=[title for key, title in now.items() if key not in before],
        near_matches=tape.near_matches, seconds=float(state.metrics["run_seconds"]))


def list_recordings() -> list[dict[str, Any]]:
    """Every recorded app, and whether its run can start now."""
    from concurrent.futures import ThreadPoolExecutor

    def describe(app: App) -> dict[str, Any]:
        header = load_tape(app.name).header
        problem = start_problem(app, header)
        return {"name": app.name, "title": app.title, "target_url": app.url, "spec": app.spec,
                "recorded_at": header["recorded_at"], "seconds": header["seconds"],
                "bug_count": len(header["bugs_reported"]), "problem": problem,
                "command": app.start_command if problem else "", "changed": out_of_date(app, header)}

    recorded = [app for app in load_apps().values() if tape_path(app.name).is_file()]
    with ThreadPoolExecutor(max_workers=max(1, len(recorded))) as pool:
        return list(pool.map(describe, recorded))
