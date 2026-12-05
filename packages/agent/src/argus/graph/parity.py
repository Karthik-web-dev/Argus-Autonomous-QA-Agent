"""Sequential-vs-parallel parity runs for the D-06 test-phase fan-out.

Runs the real graph against a target with the deterministic, browser-backed roles
(crawler, playbook, tester, oracles) and no model calls: the spec parser, binder,
gate, Red Team, reporter and exporter are pass-throughs, because parity is a property
of the test phase. Used by the parity test and ``benchmarks/scripts/parallel_speedup.py``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from argus_contracts.artifacts import RunArtifactLayout
from argus_contracts.models import (
    BugReport,
    ElementCatalogEntry,
    Evidence,
    Finding,
    GateResult,
    Spec,
    TestCase,
    VerificationResult,
)


class _SpecParser:
    def parse(self, description: str) -> Spec:
        return Spec(description=description)


class _Binder:
    """Playbook cases already carry concrete locators; keep them as they are."""

    def bind(self, test_cases: Sequence[TestCase], elements: Sequence[ElementCatalogEntry]) -> list[TestCase]:
        return list(test_cases)


class _Gate:
    def evaluate(self, finding: Finding, evidence: Evidence) -> GateResult:
        return GateResult(finding_id=finding.id, verdict="ACCEPTED", attempts=0, successes=0, threshold=0.0)


class _RedTeam:
    def verify(self, finding: Finding, spec: Spec, evidence: Evidence) -> VerificationResult:
        return VerificationResult(finding_id=finding.id, verdict="INCONCLUSIVE", reason="parity run")


class _Reporter:
    def build(self, findings, gates, verifications, evidence) -> list[BugReport]:
        return []


class _Exporter:
    def export(self, test_cases: Sequence[TestCase], output_dir: Path) -> list[Path]:
        return []


@dataclass(frozen=True)
class ParityRun:
    workers: int
    signatures: frozenset[str]
    # signature -> "oracle: what it saw (case id)", to explain a parity difference
    described: dict[str, str]
    test_results: int
    test_phase_seconds: float
    worker_seconds: dict[str, float]


def offline_components(layout: RunArtifactLayout, target_url: str) -> dict:
    from argus.supervisor.live_components import (
        LiveEventBus,
        LiveExplorer,
        LiveOracle,
        LivePlaybook,
        LiveTester,
    )

    return {
        "event_bus": LiveEventBus(layout),
        "spec_parser": _SpecParser(),
        "explorer": LiveExplorer(layout),
        "playbook": LivePlaybook(),
        "binder": _Binder(),
        "tester": LiveTester(layout),
        "oracle": LiveOracle(target_url),
        "gate": _Gate(),
        "red_team": _RedTeam(),
        "reporter": _Reporter(),
        "exporter": _Exporter(),
    }


def run_pipeline(target_url: str, output_dir: Path, run_id: str, *, workers: int,
                 spec: str = "Parity run: exercise the app with the playbook",
                 replay: bool | None = None) -> ParityRun:
    """One full graph run; returns its findings' symptom signatures and test-phase timing.

    ``replay`` forces the C-08 DOM recorder on or off for this run (default: the setting).
    """
    from dataclasses import replace

    from argus import config
    from argus.graph.build import run_supervisor

    layout = RunArtifactLayout(Path(output_dir) / "runs", run_id)
    saved = config.settings
    if replay is not None:
        config.settings = replace(saved, replay_enabled=replay)
    try:
        result = run_supervisor(offline_components(layout, target_url), target_url=target_url,
                                spec_description=spec, output_dir=output_dir, run_id=run_id,
                                test_workers=workers)
    finally:
        config.settings = saved
    state = result["state"]
    return ParityRun(
        workers=workers,
        signatures=frozenset(finding.symptom_signature for finding in state.findings),
        described={finding.symptom_signature: f"{finding.oracle_id}: {finding.actual} ({finding.evidence_ref})"
                   for finding in state.findings},
        test_results=len(state.test_results),
        test_phase_seconds=float(state.metrics.get("test_phase_seconds", 0.0)),
        worker_seconds=dict(state.metrics.get("test_worker_seconds", {})),
    )
