"""Bugs a live all-bugs shop run missed or miscounted, replayed with every planted bug on."""

from __future__ import annotations

import asyncio

import pytest
from argus.browser.session import BrowserSessionFactory
from argus.graph.build import _attach_other_screencasts
from argus.oracles import Execution, evaluate
from argus.oracles.console import ConsoleOracle
from argus.perception.a11y import capture_element_catalog
from argus.reporter.deduplicator import deduplicate_findings
from argus.reporter.document import build_report_html, merge_reports
from argus.reporter.plain_language import human_title
from argus.supervisor.live_components import LivePlaybook, LiveTester
from argus_contracts.artifacts import RunArtifactLayout
from argus_contracts.models import BugReport, Evidence, Spec, Step
from argus_contracts.models import TestCase as Case
from argus_contracts.models import TestResult as Result
from test_b06_integration import demo_app

CHECKS = ("security-sql-injection", "list-malformed-filter", "form-empty-required",
          "form-throttled-network", "list-large-page", "form-offline-toggle")


async def _catalog(url, artifact_dir):
    async with BrowserSessionFactory(artifact_dir=artifact_dir) as factory:
        session, _ = await factory.new_context()
        await session.page.goto(url, wait_until="networkidle")
        elements = await capture_element_catalog(session.page)
        await session.close()
        return elements


def test_live_selection_reports_each_bug_on_its_own(tmp_path):
    with demo_app("demo-shop", "DEMO") as url:
        playbook = LivePlaybook()
        playbook.set_elements(asyncio.run(_catalog(url, tmp_path / "catalog")))
        cases = [case for case in playbook.generate(Spec(description="test the site"))
                 if case.id.removeprefix("playbook-").rsplit("-element-", 1)[0] in CHECKS]
        layout = RunArtifactLayout(tmp_path, "shop").initialize()
        results = LiveTester(layout).run_shard(cases, url, worker_id=0)
    findings, evidence = [], {}
    for case, result in zip(cases, results, strict=True):
        for finding in evaluate(Execution(test_case=case, result=result, target_url=url)):
            findings.append(finding)
            evidence.setdefault(finding.id, result.evidence)
    titles = [human_title(group[0].oracle_id, group[0].actual, group[0].steps)
              for group in deduplicate_findings(findings, evidence)]
    for expected in ("a quote in the input", "a % sign in the input", "Asking for 500 items", "2 times",
                     "The page says it worked", "accepts empty input"):
        assert sum(expected in title for title in titles) == 1, (expected, titles)
    assert not any("Failed to fetch" in title for title in titles), titles


def _report(n, title):
    return BugReport(id=f"r{n}", title=title, severity="P1", category="functional", steps=[], expected="x", actual=title,
                     evidence=Evidence(finding_id=f"f{n}"), affected_paths=[f"/{n}"],
                     replay_ref={"path": f"replays/{n}.gz", "offset_ms": 0})


def test_the_run_and_the_pdf_count_the_same_bugs():
    reports = [_report(1, "Wrong total"), _report(2, "Broken link"), _report(3, "Wrong total")]
    merged = _attach_other_screencasts(reports, [], {})
    assert [item.id for item in merged] == ["r1", "r2"]
    assert [ref.path for ref in merged[0].also_seen] == ["replays/3.gz"]
    assert merged[0].affected_paths == ["/1", "/3"]
    assert merge_reports(merged) == merged
    assert "2 verified bugs found" in build_report_html(merged, target_url="http://shop.test", run_id="r")


def test_a_probe_that_runs_out_of_time_is_not_a_bug(tmp_path, monkeypatch):
    async def slow(*_args, **_kwargs):
        await asyncio.sleep(30)

    monkeypatch.setattr("argus.agents.security_probes.assert_no_open_redirect", slow)
    case = Case(id="redirect", journey="j", description="d", expected="ok",
                steps=[Step(action="assert_no_open_redirect", timeout_ms=300)])
    layout = RunArtifactLayout(tmp_path, "slow").initialize()
    [result] = LiveTester(layout).run_shard([case], "data:text/html,<p>x</p>", worker_id=0)
    assert result.verdict == "INCONCLUSIVE" and "did not finish" in result.evidence.actual


@pytest.mark.parametrize(("action", "count"), [("assert_offline_feedback", 0), ("click", 1)])
def test_failed_fetch_counts_unless_the_check_went_offline(action, count):
    steps = [Step(action=action, locator="role=button")]
    evidence = Evidence(steps=steps, console=[{"level": "error", "message": "Failed to fetch", "step_index": 0}])
    case = Case(id="c", journey="j", description="d", expected="ok", steps=steps)
    result = Result(test_id="c", verdict="PASS", evidence=evidence, duration_ms=1)
    assert len(ConsoleOracle().evaluate(Execution(test_case=case, result=result, target_url="http://x.test"))) == count
