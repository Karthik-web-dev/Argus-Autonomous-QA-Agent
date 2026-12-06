"""One zip with everything a team needs to act on a run: the reports and runnable tests.

Built on demand from the run folder, so nothing is stored twice:

    bug_report.pdf / .html, bug_reports.md / .json, junit.xml, github_issues/*.md
    tests/  the exported Playwright project (config, repro specs, generated specs, CI workflow)
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

#: Report files copied to the zip root (missing ones are skipped).
REPORT_FILES = ("bug_report.pdf", "bug_report.html", "bug_reports.md", "bug_reports.json", "junit.xml")
#: Files and folders of the exported Playwright project, relative to the run folder.
PROJECT_ITEMS = ("package.json", "playwright.config.ts", "tests", ".github")

_README = """# Argus run {run_id}

Target: {target_url}

- `bug_report.pdf` / `bug_report.html`: the bug report to share.
- `bug_reports.md` / `bug_reports.json`: the same reports as Markdown and JSON.
- `github_issues/`: one ready-to-file GitHub issue per bug
  (`gh issue create --title "..." --body-file github_issues/01-....md`).
- `junit.xml`: every test Argus ran, for CI test reporters.
- `tests/`: a Playwright project. Each bug has a repro test in `tests/tests/repro/`.

Run the tests:

    cd tests
    npm install
    npx playwright install chromium
    BASE_URL={target_url} npx playwright test
"""


def build_bundle(run_dir: Path, *, run_id: str, target_url: str) -> bytes:
    """Zip the run's reports and Playwright project; the reports must already be written."""
    reports_dir = run_dir / "reports"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("README.md", _README.format(run_id=run_id, target_url=target_url))
        for name in REPORT_FILES:
            path = reports_dir / name
            if path.is_file():
                archive.write(path, name)
        issues = reports_dir / "github_issues"
        if issues.is_dir():
            for path in sorted(issues.glob("*.md")):
                archive.write(path, f"github_issues/{path.name}")
        for item in PROJECT_ITEMS:
            source = run_dir / item
            if source.is_file():
                archive.write(source, f"tests/{item}")
            elif source.is_dir():
                for path in sorted(source.rglob("*")):
                    if path.is_file() and "node_modules" not in path.parts:
                        archive.write(path, f"tests/{path.relative_to(run_dir).as_posix()}")
    return buffer.getvalue()
