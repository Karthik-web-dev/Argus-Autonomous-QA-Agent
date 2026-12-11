"""Render filed bug reports as a shareable HTML document and PDF.

The PDF is the artifact a team forwards: one page per bug with numbered steps,
expected vs actual, the reproduction count, and the screenshot taken at the
failing step, embedded so the file stands on its own.
"""

from __future__ import annotations

import asyncio
import base64
import html
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

from argus_contracts.models import BugReport

from argus.reporter.plain_language import (
    describe_step,
    human_title,
    infer_severity,
    is_unreadable_title,
)

_SEVERITY_COLORS = {"P0": "#b42318", "P1": "#c4320a", "P2": "#b54708", "P3": "#475467"}


_SEVERITY_LEGEND = (
    ("P0", "Critical", "A core task is completely broken (for example, customers cannot check out or sign in). Fix immediately."),
    ("P1", "High", "An important feature fails on a normal path, or data or privacy is at risk. Fix before the next release."),
    ("P2", "Medium", "Something fails in a less common case, or an accessibility problem. Schedule a fix soon."),
    ("P3", "Low", "A cosmetic or minor issue that does not stop anyone working. Fix when convenient."),
)


def _observed(report: BugReport) -> str:
    """What actually went wrong, even for reports that stored the journey outcome."""
    actual = re.sub(r"^\w*(Error|Exception): ", "", report.actual or report.evidence.actual)
    if actual.strip().rstrip(".") not in {"Journey completed", "Replay completed"}:
        return actual
    for event in report.evidence.network:
        if event.status is not None and event.status >= 400:
            endpoint = event.url.split("://", 1)[-1]
            return f"{event.method.upper()} {endpoint} returned HTTP {event.status}."
    for event in report.evidence.console:
        if event.level == "error":
            return event.message
    return actual


def _title(report: BugReport) -> str:
    """Readable title, also repairing reports filed before titles were humanized."""
    if is_unreadable_title(report.title):
        return human_title("", _observed(report), list(report.steps))
    return report.title


def _severity(report: BugReport) -> str:
    return infer_severity("", _observed(report)) or report.severity


def _failure_screenshot(report: BugReport) -> Path | None:
    """Prefer the screenshot of the failing step, else the last one captured."""
    evidence = report.evidence
    candidates: list[str] = []
    if evidence.failed_step_index is not None:
        candidates += [item.screenshot for item in evidence.step_evidence
                       if item.step_index == evidence.failed_step_index and item.screenshot]
    # Whole-page captures, newest first; an element crop alone shows too little context.
    candidates += [path for path in reversed(evidence.screenshots) if "-element" not in Path(path).stem]
    for candidate in candidates:
        path = Path(candidate)
        if path.is_file():
            return path
    return None


def _image_tag(path: Path | None) -> str:
    if path is None:
        return '<p class="muted">No screenshot was captured for this step.</p>'
    data = base64.b64encode(path.read_bytes()).decode("ascii")
    return f'<img src="data:image/png;base64,{data}" alt="Screenshot at the failing step">'


_URL_IN_TEXT = re.compile(r"(?:https?://[^\s'\"),;]+|(?<![\w/])/[\w.-]+(?:/[\w.-]+)+)")


def _named_paths(report: BugReport) -> list[str]:
    """Paths the bug itself is about: named in what happened, or recorded as affected."""
    paths = [urlparse(match).path or match for match in _URL_IN_TEXT.findall(_observed(report))]
    paths += list(report.affected_paths)
    return list(dict.fromkeys(path.rstrip(".:,;") for path in paths if path and path != "/"))


def _where_to_look(report: BugReport, target_url: str) -> str:
    """Point a developer at the failing place, using only what was observed.

    Requests the bug names come first; other failures on the page (a broken image seen
    while testing a form) are left out, so the pointer matches the bug."""
    esc = html.escape
    evidence = report.evidence
    named = _named_paths(report)
    hints: list[str] = []
    if named:
        for path in named[:2]:
            calls = [event for event in evidence.network if urlparse(event.url).path == path]
            if not calls:
                hints.append(f"<code>{esc(path)}</code>")
                continue
            first = calls[0]
            statuses = sorted({str(event.status) for event in calls if event.status is not None})
            count = f"{len(calls)} requests to" if len(calls) > 1 else "the request"
            hints.append(f"{count} <code>{esc(first.method)} {esc(path)}</code>"
                         + (f" (HTTP {', '.join(statuses)})" if statuses else ""))
    else:
        # Only what went wrong during the test's own steps, not while the page first loaded.
        hints = [f"<code>{esc(event.method)} {esc(urlparse(event.url).path or event.url)}</code> returned HTTP {event.status}"
                 for event in evidence.network if event.status is not None and event.status >= 400
                 and event.step_index is not None][:2]
    if not hints:
        hints = [f"browser error <code>{esc(event.message[:160])}</code>"
                 for event in evidence.console if event.level == "error" and event.step_index is not None
                 and not event.message.startswith("Failed to load resource")][:1]
    if not hints and evidence.failed_step_index is not None and evidence.failed_step_index < len(evidence.steps):
        step = evidence.steps[evidence.failed_step_index]
        hints = [f"the step “{esc(describe_step(step, target_url))}”"]
    if not hints:
        return "The steps above; no failing request or browser error was recorded."
    lead = "; ".join(hints)
    if "success message" in (report.actual or ""):
        lead += ", while the page showed a success message"
    return lead[0].upper() + lead[1:] + "."


_SEVERITY_NAMES = {level: name for level, name, _ in _SEVERITY_LEGEND}


def _merge(reports: list[BugReport]) -> tuple[list[BugReport], dict[str, int]]:
    """Merge reports describing the same problem, then put the most severe first."""
    merged: dict[str, BugReport] = {}
    seen_in: dict[str, int] = {}
    for report in reports:
        key = _title(report).casefold()
        merged.setdefault(key, report)
        seen_in[key] = seen_in.get(key, 0) + 1 + len(report.also_seen)
    return sorted(merged.values(), key=_severity), seen_in


def merge_reports(reports: list[BugReport]) -> list[BugReport]:
    """One report per problem, keyed like the PDF, so every view of a run counts the same bugs.

    The first report stays and lists the other tests' replays under ``also_seen``."""
    groups: dict[str, list[BugReport]] = {}
    for report in reports:
        groups.setdefault(_title(report).casefold(), []).append(report)
    merged = []
    for first, *others in groups.values():
        if others:
            refs = [*first.also_seen]
            for other in others:
                refs += [*([other.replay_ref] if other.replay_ref else []), *other.also_seen]
            own = first.replay_ref.path if first.replay_ref else None
            unique = {ref.path: ref for ref in reversed(refs) if ref.path != own}
            paths = dict.fromkeys(path for item in (first, *others) for path in item.affected_paths)
            first = first.model_copy(update={"also_seen": list(reversed(unique.values())),
                                             "affected_paths": list(paths)})
        merged.append(first)
    return merged


def _where(report: BugReport, target_url: str) -> str:
    named = _named_paths(report)
    return ", ".join(named[:3]) if named else target_url


def build_report_html(reports: list[BugReport], *, target_url: str, run_id: str, note: str = "") -> str:
    """The shareable report: a cover, a run overview, then one page per bug.

    The layout follows a problem-statement document: a labelled cover with a contents
    list, an "at a glance" table, and for each entry a small-caps label, its title, a
    three-column field table and plain headed sections."""
    esc = html.escape
    generated = datetime.now(UTC).strftime("%d %B %Y, %H:%M UTC")
    reports, seen_in = _merge(reports)
    ids = {report.id: f"BUG-{index:02d}" for index, report in enumerate(reports, 1)}
    counts = {level: sum(_severity(r) == level for r in reports) for level in ("P0", "P1", "P2", "P3")}

    contents = "".join(
        f'<li><span class="code">{ids[r.id]}</span>{esc(_title(r))}</li>' for r in reports
    ) or "<li>No bug passed the Evidence Gate in this run.</li>"
    glance = "".join(
        f"<tr><td>{ids[r.id]}</td><td>{esc(_title(r))}</td>"
        f"<td>{_severity(r)} · {_SEVERITY_NAMES[_severity(r)]}</td><td>{esc(r.category.title())}</td></tr>"
        for r in reports
    ) or '<tr><td colspan="4">No bug passed the Evidence Gate in this run.</td></tr>'
    legend = "".join(
        f"<tr><td>{level}</td><td>{name}</td><td>{esc(meaning)}</td></tr>"
        for level, name, meaning in _SEVERITY_LEGEND
    )
    tally = ", ".join(f"{counts[level]} {_SEVERITY_NAMES[level].lower()}" for level in counts if counts[level])

    pages = []
    for report in reports:
        evidence = report.evidence
        reproduction = evidence.reproduction
        steps = "".join(f"<li>{esc(describe_step(step, target_url))}</li>" for step in report.steps) \
            or "<li>No reproduction steps were captured.</li>"
        failed = [event for event in evidence.network if event.status is not None and event.status >= 400]
        errors = [event for event in evidence.console if event.level == "error"]
        signals = "".join(
            [f"<li>Request <code>{esc(event.method)} {esc(event.url)}</code> returned HTTP {event.status}.</li>"
             for event in failed[:5]]
            + [f"<li>Browser console error: <code>{esc(event.message[:300])}</code></li>" for event in errors[:5]])
        tests = seen_in[_title(report).casefold()]
        gate = (f"Reproduced {reproduction.successes} of {reproduction.attempts} times in fresh browser "
                f"sessions{f', and seen by {tests} separate tests' if tests > 1 else ''}.")
        review = ("Confirmed by an independent model review." if report.verified_by == "red_team"
                  else "Not needed: the symptom is deterministic and the Evidence Gate reproduced it.")
        repro = (f"<code>{esc(report.playwright_repro_path)}</code>, re-run with "
                 f"<code>argus verify {esc(report.id)} --url &lt;target&gt;</code>"
                 if report.playwright_repro_path else "Not generated for this bug.")
        pages.append(f"""
<section class="page">
  <p class="label">Bug report {ids[report.id]}</p>
  <h1>{esc(_title(report))}</h1>
  <table class="fields">
    <tr><th>Severity</th><th>Category</th><th>Where it happens</th></tr>
    <tr><td>{_severity(report)} · {_SEVERITY_NAMES[_severity(report)]}</td><td>{esc(report.category.title())}</td>
        <td>{esc(_where(report, target_url))}</td></tr>
  </table>
  <h2>What happened</h2>
  <p>{esc(_observed(report) or "Not recorded.")}</p>
  <h2>What should happen</h2>
  <p>{esc(report.expected or "Not stated.")}</p>
  <h2>Steps to reproduce</h2>
  <ol>{steps}</ol>
  {f"<h2>Signals observed</h2><ul>{signals}</ul>" if signals else ""}
  <h2>Screenshot at the failing step</h2>
  {_image_tag(_failure_screenshot(report))}
  <h2>How it was verified</h2>
  <table class="grid">
    <tr><th>Check</th><th>Result</th></tr>
    <tr><td><b>Evidence Gate</b><br><span>Independent re-run</span></td><td>{esc(gate)}</td></tr>
    <tr><td><b>Red Team</b><br><span>Judgment review</span></td><td>{esc(review)}</td></tr>
    <tr><td><b>Repro test</b><br><span>Playwright</span></td><td>{repro}</td></tr>
    <tr><td><b>Where to look</b><br><span>From the evidence</span></td><td>{_where_to_look(report, target_url)}</td></tr>
  </table>
</section>""")

    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>OmniAgent bug report: {esc(target_url)}</title>
<style>
  @page {{ size: A4; margin: 20mm 18mm 18mm; }}
  body {{ font-family: Helvetica, Arial, sans-serif; color: #2b2b33; font-size: 10.5pt; line-height: 1.5; margin: 0; }}
  .page {{ page-break-before: always; }}
  .label {{ font-size: 9pt; font-weight: 700; letter-spacing: .1em; text-transform: uppercase; color: #f26522; margin: 0 0 4px; }}
  h1 {{ font-size: 20pt; color: #1e1b33; margin: 0 0 8px; line-height: 1.2; padding-bottom: 8px; border-bottom: 2px solid #f26522; }}
  h2 {{ font-size: 13pt; color: #1e1b33; margin: 16px 0 5px; }}
  p {{ margin: 0 0 8px; }}
  ol, ul {{ margin: 0 0 8px; padding-left: 20px; }} li {{ margin: 2px 0; }}
  li::marker {{ color: #f26522; }}
  table {{ width: 100%; border-collapse: collapse; margin: 6px 0 10px; font-size: 9.5pt; }}
  th {{ background: #1e1b33; color: #fff; text-align: left; font-size: 9pt; padding: 6px 8px; font-weight: 700; }}
  td {{ border: 1px solid #e6e2de; padding: 6px 8px; vertical-align: top; }}
  tr:nth-child(odd) td {{ background: #f7f6f4; }}
  .fields th {{ background: #f7f6f4; color: #6b6b78; font-size: 8.5pt; text-transform: uppercase; letter-spacing: .05em; border: 1px solid #e6e2de; }}
  .fields td {{ background: #fff; font-weight: 700; color: #1e1b33; }}
  .grid td:first-child {{ width: 28%; }} .grid td span {{ color: #6b6b78; font-size: 9pt; font-weight: 400; }}
  .glance td:first-child, .legend td:first-child {{ white-space: nowrap; font-weight: 700; color: #f26522; }}
  code {{ font-family: Consolas, "Courier New", monospace; font-size: 8.5pt; word-break: break-all; }}
  img {{ max-width: 100%; max-height: 105mm; border: 1px solid #e6e2de; display: block; margin: 4px 0 8px; }}
  .muted {{ color: #6b6b78; }}
  .aside {{ border-left: 3px solid #f26522; background: #fff3ec; padding: 8px 12px; }}
  .aside b {{ color: #1e1b33; }}
  .cover {{ padding-top: 30mm; }}
  .cover .label {{ font-size: 10pt; }}
  .cover-title {{ font-size: 34pt; font-weight: 700; color: #1e1b33; line-height: 1.1; margin: 10px 0 6px; }}
  .cover-sub {{ font-size: 13pt; color: #6b6b78; margin-bottom: 30px; padding-bottom: 14px; border-bottom: 3px solid #f26522; }}
  .contents {{ list-style: none; padding: 0; border-top: 1px solid #e6e2de; }}
  .contents li {{ padding: 7px 0; border-bottom: 1px solid #e6e2de; }}
  .code {{ display: inline-block; width: 64px; font-weight: 700; font-size: 10pt; color: #f26522; }}
  .prepared {{ margin-top: 30mm; color: #6b6b78; font-size: 9.5pt; padding-top: 10px; border-top: 1px solid #e6e2de; }}
</style></head><body>
<section class="cover">
  <p class="label">OmniAgent · Autonomous QA</p>
  <div class="cover-title">Bug Report</div>
  <div class="cover-sub">{len(reports)} verified bug{"" if len(reports) == 1 else "s"} found on {esc(target_url)}</div>
  <h2>Bugs in this report</h2>
  <ul class="contents">{contents}</ul>
  <p class="prepared">Prepared by OmniAgent for {esc(target_url)}<br>Run {esc(run_id)} · {generated}{f"<br>{esc(note)}" if note else ""}</p>
</section>
<section class="page">
  <p class="label">Introduction</p>
  <h1>About this run</h1>
  <p>OmniAgent explored {esc(target_url)} like a real user, generated test cases for its main journeys and
  edge cases, and ran them in a browser. Every bug below was reproduced again in fresh browser sessions
  by the Evidence Gate before it was reported{f": {tally}" if tally else ""}.</p>
  <h2>Bugs at a glance</h2>
  <table class="glance"><tr><th>ID</th><th>Bug</th><th>Severity</th><th>Category</th></tr>{glance}</table>
  <h2>How each bug report is structured</h2>
  <ul>
    <li><b>What happened and what should happen:</b> the observed behaviour against the expected one.</li>
    <li><b>Steps to reproduce:</b> what a person does, in order, to see the bug.</li>
    <li><b>Evidence:</b> failed requests, console errors and the screenshot at the failing step.</li>
    <li><b>How it was verified:</b> the Evidence Gate re-run, the Red Team review and the repro test.</li>
  </ul>
  <h2>Severity levels</h2>
  <table class="legend"><tr><th>Level</th><th>Name</th><th>Meaning</th></tr>{legend}</table>
  <p class="aside"><b>Reading "reproduced 2 of 2".</b> OmniAgent repeated the steps in that many fresh browser
  sessions and saw the problem every time, so it is not a one-off glitch.</p>
</section>
{"".join(pages)}
</body></html>"""


_HEADER = ('<div style="width:100%;font:8px Helvetica,Arial,sans-serif;color:#6b6b78;padding:0 18mm;'
           'display:flex;justify-content:space-between"><span><b style="color:#f26522">OMNIAGENT</b> · Autonomous QA · Bug Report</span>'
           '<span class="pageNumber"></span></div>')


async def render_pdf(html_source: str, destination: Path) -> Path:
    """Render HTML to PDF with Chromium.

    Chromium runs as a subprocess, which on Windows needs a Proactor event loop. Servers
    such as ``uvicorn --reload`` run on a Selector loop there, so render on a private
    Proactor loop in a worker thread instead of failing with NotImplementedError."""
    if sys.platform == "win32" and not isinstance(asyncio.get_running_loop(), asyncio.ProactorEventLoop):
        return await asyncio.to_thread(_render_on_proactor, html_source, destination)
    return await _render_pdf(html_source, destination)


def _render_on_proactor(html_source: str, destination: Path) -> Path:
    loop = asyncio.ProactorEventLoop()  # type: ignore[attr-defined]  # Windows only
    try:
        return loop.run_until_complete(_render_pdf(html_source, destination))
    finally:
        loop.close()


async def _render_pdf(html_source: str, destination: Path) -> Path:
    from playwright.async_api import async_playwright

    destination.parent.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        try:
            page = await browser.new_page()
            await page.set_content(html_source, wait_until="load")
            await page.pdf(path=str(destination), format="A4", print_background=True,
                           display_header_footer=True, header_template=_HEADER,
                           footer_template="<span></span>",
                           margin={"top": "20mm", "bottom": "18mm", "left": "18mm", "right": "18mm"})
        finally:
            await browser.close()
    return destination


def render_pdf_file(html_path: Path, destination: Path) -> Path:
    """Render an already written HTML report to PDF."""
    return asyncio.run(render_pdf(html_path.read_text(encoding="utf-8"), destination))


def write_report_documents(reports: list[BugReport], reports_dir: Path, *,
                           target_url: str, run_id: str) -> dict[str, Path]:
    """Write bug_report.html and bug_report.pdf; the PDF is best-effort."""
    reports_dir.mkdir(parents=True, exist_ok=True)
    source = build_report_html(reports, target_url=target_url, run_id=run_id)
    html_path = reports_dir / "bug_report.html"
    html_path.write_text(source, encoding="utf-8")
    written = {"html": html_path}
    written["pdf"] = asyncio.run(render_pdf(source, reports_dir / "bug_report.pdf"))
    return written
