"""Re-run an exported repro test against a target URL (C-05 ``argus verify``).

A repro spec asserts that the buggy symptom is *absent*, so it fails while the
bug exists and passes once it is fixed.  :func:`verify_repro` runs one repro
file with ``npx playwright test`` and classifies the outcome:

* ``PASS``  - Playwright exited 0: the bug is not reproducible on the target.
* ``FAIL``  - a test really failed: the bug is still present.
* ``ERROR`` - verification could not be performed (no Node, no repro file,
  missing dependencies, unreachable target, timeout, ...).  This is kept apart
  from ``FAIL`` so a dead server never looks like "bug still present".
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

import httpx

from argus.config import settings
from argus.reporter.playwright_export import safe_test_filename

_OUTPUT_TAIL_LINES = 40
# Playwright's reporters print a summary line such as "  1 failed" when a test
# really fails; a crash or config error exits non-zero without it.
_FAILED_SUMMARY = re.compile(r"^\s*\d+ failed\b", re.MULTILINE)
# A "failed" test caused by the environment (browser missing, target down) says
# nothing about the bug, so it must be reported as ERROR, not FAIL.
_INFRASTRUCTURE_MARKERS = (
    "browserType.launch",
    "Executable doesn't exist",
    "net::ERR_CONNECTION_REFUSED",
    "net::ERR_NAME_NOT_RESOLVED",
)
_PLAYWRIGHT_PACKAGE = Path("node_modules") / "@playwright" / "test"


class VerifyStatus(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    ERROR = "ERROR"


@dataclass(frozen=True)
class VerifyResult:
    bug_id: str
    status: VerifyStatus
    base_url: str
    exit_code: int | None = None
    repro_path: Path | None = None
    output_tail: str = ""
    error: str | None = None


def _runs_root() -> Path:
    return settings.artifact_dir / "runs"


def _project_root_for(repro_path: Path) -> Path:
    """``<root>/tests/repro/<id>.spec.ts`` -> ``<root>`` (holds the Playwright config)."""
    return repro_path.parent.parent.parent


def find_repro(
    bug_id: str,
    *,
    run_dir: Path | None = None,
    project_dir: Path | None = None,
    runs_root: Path | None = None,
) -> Path:
    """Locate ``tests/repro/<bug_id>.spec.ts``.

    ``project_dir`` (an exported suite) wins, then ``run_dir``; otherwise every
    run under the artifacts folder is searched.  Raises ``FileNotFoundError`` for
    no match and ``ValueError`` when several runs match (pass ``--run-id``).
    """
    filename = f"{safe_test_filename(bug_id)}.spec.ts"
    explicit = project_dir or run_dir
    if explicit is not None:
        candidate = explicit / "tests" / "repro" / filename
        if not candidate.is_file():
            raise FileNotFoundError(f"No repro file at {candidate}")
        return candidate

    root = runs_root if runs_root is not None else _runs_root()
    matches = sorted(root.glob(f"*/tests/repro/{filename}")) if root.is_dir() else []
    if not matches:
        raise FileNotFoundError(f"No repro file {filename} found under {root}")
    if len(matches) > 1:
        runs = ", ".join(match.parents[2].name for match in matches)
        raise ValueError(f"Several runs contain {filename} ({runs}); choose one with --run-id")
    return matches[0]


def _find_npx() -> str | None:
    return shutil.which("npx.cmd") or shutil.which("npx")


def _find_npm() -> str | None:
    return shutil.which("npm.cmd") or shutil.which("npm")


def _tail(text: str, lines: int = _OUTPUT_TAIL_LINES) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


def _target_reachable(base_url: str) -> str | None:
    """Return an error message when the target cannot be reached, else ``None``.

    Any HTTP response counts as reachable: a page may be broken on purpose.
    """
    try:
        httpx.get(base_url, timeout=5.0, follow_redirects=True)
    except httpx.HTTPError as exc:
        return f"Target {base_url} is unreachable: {exc}"
    return None


def _install_dependencies(project_root: Path, timeout_s: int) -> str | None:
    npm = _find_npm()
    if npm is None:
        return "npm not found; cannot install dependencies"
    try:
        completed = subprocess.run(
            [npm, "install", "--no-audit", "--no-fund"],
            cwd=project_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return f"npm install timed out after {timeout_s}s"
    if completed.returncode != 0:
        return "npm install failed:\n" + _tail(completed.stdout + completed.stderr)
    return None


def verify_repro(
    bug_id: str,
    base_url: str,
    *,
    run_dir: Path | None = None,
    project_dir: Path | None = None,
    runs_root: Path | None = None,
    timeout_s: int = 120,
    install_deps: bool = False,
) -> VerifyResult:
    """Run the repro for ``bug_id`` against ``base_url`` and classify the result."""

    def error(message: str, repro: Path | None = None, tail: str = "") -> VerifyResult:
        return VerifyResult(
            bug_id=bug_id,
            status=VerifyStatus.ERROR,
            base_url=base_url,
            repro_path=repro,
            output_tail=tail,
            error=message,
        )

    if not bug_id.strip():
        return error("bug_id must not be empty")
    if not re.match(r"^https?://", base_url):
        return error("Target URL must start with http:// or https://")

    try:
        repro_path = find_repro(
            bug_id, run_dir=run_dir, project_dir=project_dir, runs_root=runs_root
        )
    except (FileNotFoundError, ValueError) as exc:
        return error(str(exc))
    project_root = _project_root_for(repro_path)

    npx = _find_npx()
    if npx is None:
        return error("Node.js/npx not found; install Node.js to run repro tests", repro_path)

    if not (project_root / _PLAYWRIGHT_PACKAGE).is_dir():
        if not install_deps:
            return error(
                f"@playwright/test is not installed in {project_root}; run `npm install` "
                "there or pass --install",
                repro_path,
            )
        install_error = _install_dependencies(project_root, timeout_s)
        if install_error is not None:
            return error(install_error, repro_path)

    unreachable = _target_reachable(base_url)
    if unreachable is not None:
        return error(unreachable, repro_path)

    relative = repro_path.relative_to(project_root).as_posix()
    try:
        completed = subprocess.run(
            [npx, "playwright", "test", relative, "--reporter=line"],
            cwd=project_root,
            env={**os.environ, "BASE_URL": base_url},
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return error(f"Repro run timed out after {timeout_s}s", repro_path)
    except OSError as exc:
        return error(f"Could not start Playwright: {exc}", repro_path)

    full_output = completed.stdout + "\n" + completed.stderr
    output = _tail(full_output)
    if completed.returncode == 0:
        status = VerifyStatus.PASS
    elif any(marker in full_output for marker in _INFRASTRUCTURE_MARKERS):
        return error(
            "The test could not run (browser or network problem), so the bug state is unknown",
            repro_path,
            output,
        )
    elif _FAILED_SUMMARY.search(full_output):
        status = VerifyStatus.FAIL
    else:
        return error(
            f"Playwright exited {completed.returncode} without a failed-test summary",
            repro_path,
            output,
        )
    return VerifyResult(
        bug_id=bug_id,
        status=status,
        base_url=base_url,
        exit_code=completed.returncode,
        repro_path=repro_path,
        output_tail=output,
    )
