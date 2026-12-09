"""Mutation check: do the exported Playwright tests catch the planted bugs? (PR-08)

Runs an exported Argus test suite once against the clean app, then once per planted
bug with only that bug's flag switched on. A bug is *caught* when at least one test
that passed on clean fails with the bug on.

    python benchmarks/scripts/mutation_check.py --suite artifacts/runs/<run_id>/tests
    python benchmarks/scripts/mutation_check.py --suite <exported project> --bugs all --install
    python benchmarks/scripts/mutation_check.py --suite <exported project> --bugs BUG-FN-01,BUG-FN-04

`--suite` is a directory holding the exported `playwright.config.ts` (a run's `tests/`
directory, or a run directory that contains one). Each variant gets a fresh app
process on a free port, so no state leaks between variants. Results go to
`<output>/mutation_check.json` and `<output>/mutation_check.md`; the headline is
"Tests catch N of M dev bugs".

Exit codes: 0 - clean is fully green and every variant ran; 1 - clean is not fully
green; 2 - the check could not run (no npx, no suite, app did not start, a variant
produced no report).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BENCH = ROOT / "benchmarks"
DEFAULT_APP = "sample-realworld"
# PR-02's buggy-v1 set: the nine dev functional bugs.
DEFAULT_BUG_PREFIX = "BUG-FN-"
CLEAN_FLAGS = "none"  # every app ignores it; demo apps treat an unset BUGS as DEMO
CLEAN = "clean"

PASSED, FAILED, SKIPPED = "passed", "failed", "skipped"


class MutationCheckError(RuntimeError):
    """The check could not run; nothing can be said about the bugs."""


@dataclass(frozen=True)
class VariantRun:
    """One run of the suite: ``tests`` maps a stable test key to passed/failed/skipped."""

    variant: str
    flags: str
    tests: dict[str, str]
    duration_s: float = 0.0
    error: str = ""

    @property
    def failed(self) -> list[str]:
        return sorted(key for key, status in self.tests.items() if status == FAILED)


@dataclass
class BugOutcome:
    bug_id: str
    title: str
    layer: str
    caught: bool
    caught_by: list[str] = field(default_factory=list)
    error: str = ""


# ------------------------------------------------------------------ manifest


def load_manifest(path: Path = BENCH / "manifest.json") -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def select_bugs(manifest: dict, *, app: str, bugs: str | None = None, split: str = "dev") -> list[dict]:
    """Pick the bugs to mutate. ``bugs`` is None (PR-02 functional set), ``all``, or a comma list."""
    pool = [bug for bug in manifest["bugs"] if bug["app"] == app and bug["split"] == split]
    if bugs is None:
        chosen = [bug for bug in pool if bug["id"].startswith(DEFAULT_BUG_PREFIX)] or pool
    elif bugs.strip().lower() == "all":
        chosen = pool
    else:
        wanted = [item.strip() for item in bugs.split(",") if item.strip()]
        by_id = {bug["id"]: bug for bug in pool}
        unknown = [item for item in wanted if item not in by_id]
        if unknown:
            raise MutationCheckError(f"not {split} bugs of {app} in the manifest: {', '.join(unknown)}")
        chosen = [by_id[item] for item in wanted]
    if not chosen:
        raise MutationCheckError(f"no {split} bugs for app {app!r} in the manifest")
    return chosen


def bug_flags(bug: dict) -> str:
    """The BUGS value that switches on exactly this bug (manifest ``flag`` is ``BUGS=<value>``)."""
    flag = str(bug.get("flag") or "")
    name, _, value = flag.partition("=")
    if name.strip() != "BUGS" or not value.strip():
        raise MutationCheckError(f"{bug['id']}: unsupported flag {flag!r}; expected BUGS=<id>")
    return value.strip()


# ------------------------------------------------------------ report parsing


def _slashes(path: object) -> str:
    return str(path or "").replace("\\", "/")


def _walk_specs(suite: dict, parents: tuple[str, ...]) -> Iterator[tuple[tuple[str, ...], dict]]:
    title = suite.get("title") or ""
    # A file-level suite's title is the file path (with backslashes on Windows); keep it
    # out of the name, the file is already in the key.
    is_file_suite = _slashes(title) == _slashes(suite.get("file"))
    here = parents if not title or is_file_suite else (*parents, title)
    for spec in suite.get("specs", []):
        yield here, spec
    for child in suite.get("suites", []):
        yield from _walk_specs(child, here)


def _test_status(test: dict) -> str:
    status = test.get("status")
    if status == "skipped":
        return SKIPPED
    if status in ("expected", "flaky"):
        # retries are off in this check, but a flaky pass still counts as a pass
        return PASSED
    if status == "unexpected":
        return FAILED
    results = test.get("results") or []
    last = results[-1].get("status") if results else None
    if last == "skipped":
        return SKIPPED
    return PASSED if last == "passed" else FAILED


def parse_playwright_report(report: dict) -> dict[str, str]:
    """Flatten Playwright's JSON reporter output to ``{"<file> :: <title> [<project>]": status}``."""
    tests: dict[str, str] = {}
    for suite in report.get("suites", []):
        for parents, spec in _walk_specs(suite, ()):
            file = _slashes(spec.get("file") or suite.get("file"))
            name = " > ".join((*parents, spec.get("title") or ""))
            for test in spec.get("tests") or [{}]:
                project = test.get("projectName") or ""
                key = f"{file} :: {name}" + (f" [{project}]" if project else "")
                tests[key] = _test_status(test) if test else (PASSED if spec.get("ok") else FAILED)
    return tests


# ---------------------------------------------------------------- summarize


def summarize(clean: VariantRun, variants: dict[str, VariantRun], bugs: Sequence[dict]) -> dict:
    """Score the variant runs against the clean run. Pure: no processes, no files."""
    green = sorted(key for key, status in clean.tests.items() if status == PASSED)
    green_set = set(green)
    clean_failed = clean.failed
    outcomes: list[BugOutcome] = []
    for bug in bugs:
        run = variants.get(bug["id"])
        if run is None or run.error:
            outcomes.append(BugOutcome(bug["id"], bug.get("title", ""), bug.get("layer", ""), False,
                                       error=(run.error if run else "not run")))
            continue
        # A test that is already red on clean says nothing about this bug.
        caught_by = [key for key in run.failed if key in green_set]
        outcomes.append(BugOutcome(bug["id"], bug.get("title", ""), bug.get("layer", ""),
                                   bool(caught_by), caught_by))

    caught = [o for o in outcomes if o.caught]
    errored = [o for o in outcomes if o.error]
    by_kind = {kind: sum(any(f"/{kind}/" in key or key.startswith(f"{kind}/") for key in o.caught_by)
                         for o in outcomes)
               for kind in ("generated", "repro")}
    test_catches = {key: sorted(o.bug_id for o in outcomes if key in o.caught_by) for key in green}
    total = len(outcomes)
    return {
        "headline": f"Tests catch {len(caught)} of {total} dev bugs",
        "caught": len(caught),
        "total": total,
        "catch_rate": round(len(caught) / total, 4) if total else 0.0,
        "caught_by_kind": by_kind,
        "clean": {
            "flags": clean.flags,
            "tests": len(clean.tests),
            "passed": len(green),
            "failed": clean_failed,
            "skipped": sorted(k for k, s in clean.tests.items() if s == SKIPPED),
            "fully_green": bool(clean.tests) and not clean_failed and not clean.error,
            "error": clean.error,
        },
        "bugs": [asdict(o) for o in outcomes],
        "errors": [o.bug_id for o in errored],
        "tests": [{"test": key, "catches": bugs_caught} for key, bugs_caught in test_catches.items()],
    }


def render_markdown(summary: dict, *, suite: str = "", app: str = "") -> str:
    clean = summary["clean"]
    facts = [
        f"- App: `{app}`" if app else None,
        f"- Suite: `{suite}`" if suite else None,
        f"- Generated: {summary['generated_at']}" if summary.get("generated_at") else None,
        f"- Clean build: {clean['passed']}/{clean['tests']} tests passed - "
        + ("**fully green**" if clean["fully_green"] else "**NOT green**"),
        (f"- Caught by journey tests (`tests/generated`): {summary['caught_by_kind']['generated']}; "
         f"by repro tests (`tests/repro`): {summary['caught_by_kind']['repro']}"),
    ]
    lines = [
        "# Mutation check (PR-08)",
        "",
        f"**{summary['headline']}** ({summary['catch_rate']:.0%}).",
        "",
        *(fact for fact in facts if fact),
        "",
        "| Bug | Layer | Title | Caught | Failing tests |",
        "|---|---|---|:---:|---|",
    ]
    for bug in summary["bugs"]:
        mark = "ERROR" if bug["error"] else ("yes" if bug["caught"] else "no")
        detail = bug["error"] or "<br>".join(f"`{key}`" for key in bug["caught_by"]) or "-"
        title = bug["title"].replace("|", "\\|")
        lines.append(f"| {bug['bug_id']} | {bug['layer']} | {title} | {mark} | {detail} |")
    if clean["failed"]:
        lines += ["", "## Failing on clean", "", *(f"- `{key}`" for key in clean["failed"])]
    if clean["error"]:
        lines += ["", f"Clean run error: {clean['error']}"]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------- execution


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_healthy(base_url: str, process: subprocess.Popen, timeout_s: float) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise MutationCheckError(f"app exited with code {process.returncode} before it was ready")
        try:
            with urllib.request.urlopen(base_url + "/api/health", timeout=2) as response:
                if response.status == 200:
                    return
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(0.2)
    raise MutationCheckError(f"app at {base_url} was not healthy after {timeout_s:.0f}s")


@contextmanager
def serve_app(app: str, flags: str, *, startup_timeout_s: float = 20.0) -> Iterator[str]:
    """Start ``apps/<app>/app.py`` with ``BUGS=<flags>`` on a free port; yield its base URL."""
    script = ROOT / "apps" / app / "app.py"
    if not script.is_file():
        raise MutationCheckError(f"no app script at {script}")
    port = free_port()
    env = {**os.environ, "BUGS": flags, "PORT": str(port), "PYTHONUNBUFFERED": "1"}
    process = subprocess.Popen([sys.executable, str(script)], cwd=script.parent, env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base_url = f"http://127.0.0.1:{port}"
    try:
        _wait_healthy(base_url, process, startup_timeout_s)
        yield base_url
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def find_suite(path: Path) -> Path:
    """Accept an exported project or a run directory; return the folder with playwright.config.ts."""
    path = Path(path)
    for candidate in (path, path / "tests"):
        if (candidate / "playwright.config.ts").is_file():
            return candidate
    raise MutationCheckError(f"no playwright.config.ts in {path} or {path / 'tests'}")


def _find_npx() -> str:
    npx = shutil.which("npx.cmd") or shutil.which("npx")
    if npx is None:
        raise MutationCheckError("Node.js/npx not found; install Node.js to run the exported suite")
    return npx


def ensure_dependencies(suite: Path, *, install: bool, timeout_s: int) -> None:
    if (suite / "node_modules" / "@playwright" / "test").is_dir():
        return
    if not install:
        raise MutationCheckError(f"@playwright/test is not installed in {suite}; run `npm install` "
                                 "there or pass --install")
    npm = shutil.which("npm.cmd") or shutil.which("npm")
    if npm is None:
        raise MutationCheckError("npm not found; cannot install the suite's dependencies")
    result = subprocess.run([npm, "install", "--no-audit", "--no-fund"], cwd=suite,
                            capture_output=True, text=True, timeout=timeout_s, check=False)
    if result.returncode != 0:
        tail = "\n".join((result.stdout + result.stderr).strip().splitlines()[-15:])
        raise MutationCheckError(f"npm install failed:\n{tail}")


def run_suite(suite: Path, base_url: str, *, workers: int = 1, timeout_s: int = 900,
              npx: str | None = None) -> tuple[dict[str, str], str]:
    """Run the whole suite once against ``base_url``; return (test statuses, error)."""
    npx = npx or _find_npx()
    with tempfile.TemporaryDirectory(prefix="argus-mutation-") as temp:
        report_path = Path(temp) / "report.json"
        env = {**os.environ, "BASE_URL": base_url,
               "PLAYWRIGHT_JSON_OUTPUT_NAME": str(report_path),
               "PLAYWRIGHT_JSON_OUTPUT_FILE": str(report_path)}
        env.pop("CI", None)  # the exported config turns on retries and the blob reporter under CI
        command = [npx, "playwright", "test", "--reporter=json", "--retries=0", f"--workers={workers}"]
        try:
            result = subprocess.run(command, cwd=suite, env=env, capture_output=True, text=True,
                                    timeout=timeout_s, check=False)
        except subprocess.TimeoutExpired:
            return {}, f"suite timed out after {timeout_s}s"
        raw = report_path.read_text(encoding="utf-8") if report_path.is_file() else result.stdout
    try:
        report = json.loads(raw)
    except json.JSONDecodeError:
        tail = "\n".join((result.stderr or result.stdout or "").strip().splitlines()[-10:])
        return {}, f"no JSON report (exit {result.returncode}): {tail}"
    errors = [str(item.get("message", "")).splitlines()[0] for item in report.get("errors", []) if item]
    tests = parse_playwright_report(report)
    if not tests:
        return {}, "; ".join(errors) or f"the suite ran no tests (exit {result.returncode})"
    return tests, ""


SuiteRunner = Callable[[str, str], VariantRun]


def make_runner(suite: Path, app: str, *, workers: int, timeout_s: int) -> SuiteRunner:
    npx = _find_npx()

    def run(variant: str, flags: str) -> VariantRun:
        started = time.monotonic()
        try:
            with serve_app(app, flags) as base_url:
                tests, error = run_suite(suite, base_url, workers=workers, timeout_s=timeout_s, npx=npx)
        except MutationCheckError as exc:
            tests, error = {}, str(exc)
        return VariantRun(variant, flags, tests, round(time.monotonic() - started, 2), error)

    return run


def mutation_check(bugs: Sequence[dict], runner: SuiteRunner,
                   log: Callable[[str], None] = lambda _msg: None) -> dict:
    """Run clean plus one variant per bug through ``runner`` and summarize."""
    log("clean ...")
    clean = runner(CLEAN, CLEAN_FLAGS)
    log(f"clean: {sum(s == PASSED for s in clean.tests.values())}/{len(clean.tests)} passed"
        + (f" - {clean.error}" if clean.error else ""))
    if clean.error:
        raise MutationCheckError(f"clean run failed: {clean.error}")
    variants: dict[str, VariantRun] = {}
    for bug in bugs:
        log(f"{bug['id']} ...")
        run = runner(bug["id"], bug_flags(bug))
        variants[bug["id"]] = run
        log(f"{bug['id']}: {len(run.failed)} failing" + (f" - {run.error}" if run.error else ""))
    summary = summarize(clean, variants, bugs)
    summary["runs"] = {name: {"flags": run.flags, "duration_s": run.duration_s, "error": run.error,
                              "failed": run.failed}
                       for name, run in {CLEAN: clean, **variants}.items()}
    return summary


def write_results(summary: dict, output: Path, *, suite: str, app: str) -> tuple[Path, Path]:
    output.mkdir(parents=True, exist_ok=True)
    json_path = output / "mutation_check.json"
    md_path = output / "mutation_check.md"
    json_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(render_markdown(summary, suite=suite, app=app), encoding="utf-8")
    return json_path, md_path


def exit_code(summary: dict) -> int:
    if summary["errors"]:
        return 2
    return 0 if summary["clean"]["fully_green"] else 1


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check that exported tests catch the planted bugs")
    parser.add_argument("--suite", type=Path, required=True,
                        help="exported Playwright project (or a run directory containing tests/)")
    parser.add_argument("--app", default=DEFAULT_APP, help="app under apps/ to run, as named in the manifest")
    parser.add_argument("--bugs", default=None,
                        help=f"comma-separated bug ids, or 'all'; default: the {DEFAULT_BUG_PREFIX}* set")
    parser.add_argument("--manifest", type=Path, default=BENCH / "manifest.json")
    parser.add_argument("--output", type=Path, default=BENCH / "runs" / "mutation-check")
    parser.add_argument("--workers", type=int, default=1,
                        help="Playwright workers; 1 keeps the in-memory app state deterministic")
    parser.add_argument("--timeout", type=int, default=900, help="seconds allowed per suite run")
    parser.add_argument("--install", action="store_true",
                        help="run npm install in the suite first when @playwright/test is missing")
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        suite = find_suite(args.suite)
        bugs = select_bugs(load_manifest(args.manifest), app=args.app, bugs=args.bugs)
        ensure_dependencies(suite, install=args.install, timeout_s=args.timeout)
        runner = make_runner(suite, args.app, workers=args.workers, timeout_s=args.timeout)
        summary = mutation_check(bugs, runner, log=lambda msg: print(msg, file=sys.stderr, flush=True))
    except MutationCheckError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    summary["generated_at"] = datetime.now(UTC).replace(microsecond=0).isoformat()
    json_path, md_path = write_results(summary, args.output, suite=str(args.suite), app=args.app)
    print(summary["headline"] + ("" if summary["clean"]["fully_green"] else " (clean is NOT green)"))
    print(f"results: {json_path}\n         {md_path}")
    return exit_code(summary)


if __name__ == "__main__":
    sys.exit(main())
