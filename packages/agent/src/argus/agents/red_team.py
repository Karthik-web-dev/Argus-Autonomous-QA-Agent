"""Red Team: an independent model re-checks findings that rest on a judgment (C-07).

The evidence gate has already shown that a finding reproduces. What the gate cannot tell is
whether a reliably reproducing symptom is actually a bug, which matters when the expectation
itself came from a model (a generated journey's assertion, a spec claim). For those findings a
different model (the ``strong_alt`` tier, never the Explorer's) sees only the spec claim and the
evidence bundle and decides whether the evidence really contradicts the claim.

Findings from deterministic oracles (HTTP status, console errors, network correlation,
invariants, security headers, and the playbook's fixed checks) are not sent to the model: their evidence is the
bug, and a model second-guessing a 404 or a 500 only adds false rejections. Those get
``SKIPPED``.

Variation replays were removed: they repeated the gate's job and, in practice, rejected
reproducible planted bugs ("0/4 replays reproduced it") because the replays did not match the
original run's conditions.

Verdicts: ``CONFIRMED`` (the model sees a violation), ``REFUTED`` (not a violation),
``INCONCLUSIVE`` (unclear, or the review could not run) and ``SKIPPED`` (no judgment needed).
Anything that stops the review from running yields INCONCLUSIVE, never CONFIRMED.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from argus_contracts.models import Evidence, Finding, Spec, VerificationResult

from argus.agents.red_team_prompt import (
    RED_TEAM_BATCH_SCHEMA,
    RED_TEAM_SCHEMA,
    RED_TEAM_SYSTEM,
    RED_TEAM_VERDICTS,
    build_batch_prompt,
    build_review_prompt,
)
from argus.config import settings as argus_settings
from argus.models import (
    ModelConfigurationError,
    ModelSettings,
    ModelTier,
    StructuredModel,
)
from argus.oracles.performance import RULE_IDS as PERFORMANCE_RULE_IDS
from argus.oracles.reaction import BLANK_ERROR_PAGE, DEAD_CONTROL

logger = logging.getLogger(__name__)

#: The Red Team always uses this tier; the Explorer must resolve to a different model.
RED_TEAM_TIER: ModelTier = "strong_alt"
#: Findings at or below this confidence from a temporal oracle must be CONFIRMED to be reported.
LOW_CONFIDENCE = 0.7
#: The evidence gate accepts a finding after this many reproductions (see ``LiveGate.decide``).
GATE_ACCEPT_MIN_SUCCESSES = 2
#: Output tokens per review (ARGUS_RED_TEAM_MAX_TOKENS); room for a reasoning model to think.
REVIEW_MAX_TOKENS = argus_settings.red_team_max_tokens
#: Findings reviewed per model call. Each costs ~1-1.5k prompt tokens.
BATCH_SIZE = 4
#: Oracles whose evidence is itself the defect; the model is never asked about these.
DETERMINISTIC_ORACLES = frozenset({"http-status", "console-error", "correlation", "invariant",
                                   "security-missing-headers", "security-cookie-flags",
                                   "security-mixed-content", BLANK_ERROR_PAGE, *PERFORMANCE_RULE_IDS})
#: Test cases from the fixed security/UX playbook assert a concrete rule, not a model's guess.
PLAYBOOK_CASE_PREFIX = "playbook-"
# Built-in checks whose verdict depends on the app's own rules (is an empty basket allowed
# to be saved?). Their findings are reviewed against the app description like journeys.
JUDGMENT_PLAYBOOK_CHECKS = ("form-empty-action",)

Verdict = Literal["CONFIRMED", "REFUTED", "INCONCLUSIVE", "SKIPPED"]


@dataclass(frozen=True)
class ModelReview:
    verdict: Literal["violation", "no_violation", "unclear"]
    reason: str
    cited_evidence: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReviewItem:
    """One finding to review: only its id, evidence and claim reach the model."""

    finding: Finding
    evidence: Evidence
    claim: str
    case_id: str | None = None


def needs_judgment(finding: Finding, case_id: str | None = None) -> bool:
    """Whether a finding rests on an expectation a model could have got wrong."""
    if requires_red_team_confirmation(finding):
        return True
    if finding.oracle_id in DETERMINISTIC_ORACLES:
        # A confident 404/500/console error is the bug itself; a low-confidence one may be
        # incidental traffic (an analytics beacon), which is what the model is good at spotting.
        return finding.confidence < LOW_CONFIDENCE
    if case_id is not None and any(case_id.startswith(f"{PLAYBOOK_CASE_PREFIX}{check}-")
                                   for check in JUDGMENT_PLAYBOOK_CHECKS):
        return True
    return not (case_id is not None and case_id.startswith(PLAYBOOK_CASE_PREFIX))


def _parse_review(data: dict) -> ModelReview:
    verdict = data.get("verdict")
    if verdict not in RED_TEAM_VERDICTS:
        raise ValueError(f"Red Team model returned an unknown verdict: {verdict!r}")
    return ModelReview(
        verdict=verdict,
        reason=str(data.get("reason", "")).strip(),
        cited_evidence=tuple(str(item) for item in data.get("cited_evidence", ())),
    )


async def review_finding(
    evidence: Evidence,
    spec_claim: str,
    *,
    gateway: StructuredModel,
    run_id: str,
) -> ModelReview:
    """Ask the Red Team model whether ``evidence`` contradicts ``spec_claim``.

    The signature is the isolation guarantee: the only inputs describing the finding are the
    evidence bundle and the claim. There is no parameter through which Explorer reasoning, the
    oracle's conclusion or the gate verdict could reach the prompt.
    """
    if not spec_claim.strip():
        raise ValueError("spec_claim must not be empty")
    data = await gateway.generate(
        tier=RED_TEAM_TIER,
        run_id=run_id,
        system=RED_TEAM_SYSTEM,
        prompt=build_review_prompt(evidence, spec_claim),
        schema=RED_TEAM_SCHEMA,
        max_tokens=REVIEW_MAX_TOKENS,
    )
    return _parse_review(data)


async def review_batch(
    items: Sequence[tuple[str, Evidence, str]],
    *,
    gateway: StructuredModel,
    run_id: str,
) -> dict[str, ModelReview]:
    """Review several (key, evidence, claim) items in one model call.

    Same isolation as ``review_finding``. Items the model leaves out, or answers with an
    unknown verdict, are missing from the result (the caller reports them INCONCLUSIVE).
    """
    if not items:
        return {}
    if len(items) == 1:
        key, evidence, claim = items[0]
        return {key: await review_finding(evidence, claim, gateway=gateway, run_id=run_id)}
    for _, _, claim in items:
        if not claim.strip():
            raise ValueError("spec_claim must not be empty")
    data = await gateway.generate(
        tier=RED_TEAM_TIER,
        run_id=run_id,
        system=RED_TEAM_SYSTEM,
        prompt=build_batch_prompt(items),
        schema=RED_TEAM_BATCH_SCHEMA,
        max_tokens=REVIEW_MAX_TOKENS * len(items),  # the gateway caps it per call
    )
    keys = {key for key, _, _ in items}
    reviews: dict[str, ModelReview] = {}
    for entry in data.get("reviews", ()):
        key = str(entry.get("item_id", ""))
        if key in keys and key not in reviews:
            try:
                reviews[key] = _parse_review(entry)
            except ValueError:
                continue
    return reviews


def claim_for_finding(finding: Finding, spec: Spec, claim_ids: Sequence[str] = ()) -> str:
    """The spec claim to review a finding against.

    Prefers the claims of the test case that produced the finding; falls back to the finding's
    own statement of expected behaviour and finally to the spec description.
    """
    statements = {claim.id: claim.statement for claim in spec.claims}
    matched = [statements[claim_id] for claim_id in claim_ids if claim_id in statements]
    if matched:
        return " ".join(matched)
    return finding.expected.strip() or spec.description


def requires_red_team_confirmation(finding: Finding) -> bool:
    """Low-confidence temporal and dead-control findings are only reported once CONFIRMED."""
    return (("temporal" in finding.oracle_id.lower() or finding.oracle_id == DEAD_CONTROL)
            and finding.confidence < LOW_CONFIDENCE)


def assert_red_team_independent(settings: ModelSettings) -> None:
    """Startup guard: the Red Team must not use the Explorer's model.

    ``ModelSettings.validate`` already rejects equal provider/model pairs; this also rejects
    pointing both roles at the same tier, which would make that comparison meaningless.
    """
    if settings.red_team_tier == settings.explorer_tier:
        raise ModelConfigurationError(
            f"Explorer and Red Team must use different model tiers (both are {settings.explorer_tier!r})."
        )
    settings.validate()


class RedTeamReviewer:
    """Reviews findings that need a judgment, several per model call."""

    def __init__(
        self,
        gateway: StructuredModel,
        *,
        run_id: str,
        settings: ModelSettings | None = None,
        batch_size: int = BATCH_SIZE,
    ) -> None:
        self.gateway = gateway
        self.run_id = run_id
        self.batch_size = max(1, batch_size)
        self.settings = settings or getattr(gateway, "settings", None)
        if self.settings is not None:
            assert_red_team_independent(self.settings)

    @property
    def configured(self) -> bool:
        """Whether the Red Team model route has been set up (test doubles are assumed ready)."""
        if self.settings is None:
            return True
        route = self.settings.routes.get(RED_TEAM_TIER)
        return route is not None and route.configured

    async def review(self, finding: Finding, evidence: Evidence, spec_claim: str,
                     *, case_id: str | None = None) -> VerificationResult:
        return (await self.review_many([ReviewItem(finding, evidence, spec_claim, case_id)]))[0]

    async def review_many(self, items: Sequence[ReviewItem]) -> list[VerificationResult]:
        """One result per item, in order. Deterministic findings are SKIPPED without a call."""

        def result(item: ReviewItem, verdict: Verdict, reason: str) -> VerificationResult:
            return VerificationResult(finding_id=item.finding.id, verdict=verdict, reason=reason)

        results: dict[int, VerificationResult] = {}
        pending: list[tuple[int, ReviewItem]] = []
        for index, item in enumerate(items):
            if not needs_judgment(item.finding, item.case_id):
                results[index] = result(item, "SKIPPED",
                                        "Not reviewed: the evidence gate reproduced this deterministic "
                                        "symptom, so no judgment is needed.")
            elif not self.configured:
                results[index] = result(item, "INCONCLUSIVE",
                                        "Red Team review is not configured: set the strong_alt model route.")
            else:
                pending.append((index, item))

        async def run_chunk(chunk: list[tuple[int, ReviewItem]]) -> None:
            try:
                reviews = await review_batch(
                    [(str(index), item.evidence, item.claim) for index, item in chunk],
                    gateway=self.gateway, run_id=self.run_id,
                )
            except Exception as exc:  # noqa: BLE001 - any model failure must degrade to INCONCLUSIVE
                logger.warning("Red Team model review failed for %d finding(s): %s", len(chunk), exc)
                for index, item in chunk:
                    results[index] = result(item, "INCONCLUSIVE",
                                            f"The Red Team model review failed: {type(exc).__name__}: {exc}")
                return
            for index, item in chunk:
                review = reviews.get(str(index))
                if review is None:
                    results[index] = result(item, "INCONCLUSIVE", "The Red Team model gave no answer for this finding.")
                elif review.verdict == "violation":
                    results[index] = result(item, "CONFIRMED", review.reason or "The evidence contradicts the claim.")
                elif review.verdict == "no_violation":
                    results[index] = result(item, "REFUTED", f"Not a violation of the spec: {review.reason}")
                else:
                    results[index] = result(item, "INCONCLUSIVE",
                                            f"The evidence does not settle the claim: {review.reason}")

        # Batches go out together; the gateway's shared rate limiter paces them.
        await asyncio.gather(*(run_chunk(pending[start:start + self.batch_size])
                               for start in range(0, len(pending), self.batch_size)))
        return [results[index] for index in range(len(items))]
