"""Red Team: try to disprove every accepted finding (C-07).

A finding is CONFIRMED only if it survives two independent attacks:

1. **Spec re-check.** A different, stronger model (the ``strong_alt`` tier, never the Explorer's)
   is shown only the spec claim and the evidence bundle and asked whether the evidence really
   contradicts the claim. This removes false positives that reproduce reliably but are not bugs,
   such as a failed analytics beacon.
2. **Variation replays.** The steps are replayed five times through ``argus.replay`` under varied
   conditions (browser, viewport, cleared session, alternate path) and the results are put to a
   flakiness vote.

Verdicts: ``CONFIRMED`` (violation and reproduced reliably), ``REFUTED`` (not a violation, or
could not be reproduced) and ``INCONCLUSIVE`` (flaky, unclear, or the review could not run).
Anything that stops the review from running yields INCONCLUSIVE, never CONFIRMED.
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Literal

from argus_contracts.models import Evidence, Finding, Spec, Step, VerificationResult

from argus.agents.red_team_prompt import (
    RED_TEAM_SCHEMA,
    RED_TEAM_SYSTEM,
    RED_TEAM_VERDICTS,
    build_review_prompt,
)
from argus.models import (
    ModelConfigurationError,
    ModelSettings,
    ModelTier,
    StructuredModel,
)
from argus.replay import ReplayResult, ReplayVariation

logger = logging.getLogger(__name__)

#: The Red Team always uses this tier; the Explorer must resolve to a different model.
RED_TEAM_TIER: ModelTier = "strong_alt"
#: Flakiness vote: five replays, and at least this share of usable ones must reproduce.
REPLAY_ATTEMPTS = 5
CONFIRM_RATIO = 0.8
#: Replays that could not run (for example a browser that is not installed) do not count either way.
MIN_USABLE_REPLAYS = 3
#: Findings at or below this confidence from a temporal oracle must be CONFIRMED to be reported.
LOW_CONFIDENCE = 0.7
#: The evidence gate accepts a finding after this many reproductions (see ``LiveGate.decide``).
GATE_ACCEPT_MIN_SUCCESSES = 2
REVIEW_MAX_TOKENS = 800

Verdict = Literal["CONFIRMED", "REFUTED", "INCONCLUSIVE"]
ReplayFn = Callable[[Finding, int, Sequence[ReplayVariation]], Awaitable[ReplayResult]]


@dataclass(frozen=True)
class ModelReview:
    verdict: Literal["violation", "no_violation", "unclear"]
    reason: str
    cited_evidence: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReplayVote:
    attempts: int
    usable: int
    reproduced: int
    outcome: Literal["REPRODUCED", "NOT_REPRODUCED", "FLAKY", "UNUSABLE"]

    @property
    def errored(self) -> int:
        return self.attempts - self.usable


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
    verdict = data.get("verdict")
    if verdict not in RED_TEAM_VERDICTS:
        raise ValueError(f"Red Team model returned an unknown verdict: {verdict!r}")
    return ModelReview(
        verdict=verdict,
        reason=str(data.get("reason", "")).strip(),
        cited_evidence=tuple(str(item) for item in data.get("cited_evidence", ())),
    )


def default_variations(alternate_steps: Sequence[Step] | None = None) -> tuple[ReplayVariation, ...]:
    """Five replay conditions: browser, viewport, cleared session and an alternate path.

    Without a known alternate route to the same state, the fifth replay uses a large desktop
    viewport instead, so the vote still sees five distinct conditions.
    """
    return (
        ReplayVariation(browser_type="chromium"),
        ReplayVariation(browser_type="chromium", viewport={"width": 390, "height": 844}),
        ReplayVariation(browser_type="chromium", clear_storage=True),
        ReplayVariation(browser_type="firefox"),
        ReplayVariation(alternate_steps=tuple(alternate_steps))
        if alternate_steps
        else ReplayVariation(viewport={"width": 1920, "height": 1080}),
    )


def vote_on_replays(result: ReplayResult) -> ReplayVote:
    """Flakiness vote over the replays that actually ran (those without an ``error``)."""
    usable = [attempt for attempt in result.attempts if attempt.error is None]
    reproduced = sum(attempt.matched for attempt in usable)
    if len(usable) < MIN_USABLE_REPLAYS:
        outcome = "UNUSABLE"
    elif reproduced == 0:
        outcome = "NOT_REPRODUCED"
    elif reproduced / len(usable) >= CONFIRM_RATIO:
        outcome = "REPRODUCED"
    else:
        outcome = "FLAKY"
    return ReplayVote(attempts=len(result.attempts), usable=len(usable), reproduced=reproduced, outcome=outcome)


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
    """Low-confidence temporal findings are only reported once the Red Team has CONFIRMED them."""
    return "temporal" in finding.oracle_id.lower() and finding.confidence < LOW_CONFIDENCE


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
    """Runs the spec re-check and the variation replays for one finding at a time."""

    def __init__(
        self,
        gateway: StructuredModel,
        *,
        run_id: str,
        replayer: ReplayFn,
        settings: ModelSettings | None = None,
        attempts: int = REPLAY_ATTEMPTS,
    ) -> None:
        self.gateway = gateway
        self.run_id = run_id
        self.replayer = replayer
        self.attempts = attempts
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

    async def review(
        self,
        finding: Finding,
        evidence: Evidence,
        spec_claim: str,
        *,
        alternate_steps: Sequence[Step] | None = None,
    ) -> VerificationResult:
        def result(verdict: Verdict, reason: str, *, attempts: int = 0,
                   refs: Sequence[str] = ()) -> VerificationResult:
            return VerificationResult(
                finding_id=finding.id, verdict=verdict, attempts=attempts,
                reason=reason, evidence_refs=list(refs),
            )

        if not self.configured:
            return result("INCONCLUSIVE", "Red Team review is not configured: set the strong_alt model route.")

        # 1. Spec re-check. Cheap, and it settles reliably reproducible non-bugs without a browser.
        try:
            review = await review_finding(evidence, spec_claim, gateway=self.gateway, run_id=self.run_id)
        except Exception as exc:  # noqa: BLE001 - any model failure must degrade to INCONCLUSIVE
            logger.warning("Red Team model review failed for %s: %s", finding.id, exc)
            return result("INCONCLUSIVE", f"The Red Team model review failed: {type(exc).__name__}: {exc}")
        if review.verdict == "no_violation":
            return result("REFUTED", f"Not a violation of the spec: {review.reason}")
        if review.verdict == "unclear":
            return result("INCONCLUSIVE", f"The evidence does not settle the claim: {review.reason}")

        # 2. Variation replays and the flakiness vote.
        replayable = finding.model_copy(update={"steps": list(evidence.steps) or list(finding.steps)})
        try:
            replayed = await self.replayer(replayable, self.attempts, default_variations(alternate_steps))
        except Exception as exc:  # noqa: BLE001 - a replay infrastructure failure is not a verdict
            logger.warning("Red Team replays failed for %s: %s", finding.id, exc)
            return result("INCONCLUSIVE", f"The replays could not run: {type(exc).__name__}: {exc}")
        vote = vote_on_replays(replayed)
        refs = [attempt.evidence.trace_path for attempt in replayed.attempts if attempt.evidence.trace_path]
        tally = f"{vote.reproduced}/{vote.usable} replays reproduced it"
        if vote.errored:
            tally += f" ({vote.errored} could not run)"
        if vote.outcome == "REPRODUCED":
            return result("CONFIRMED", f"{review.reason} {tally}.", attempts=vote.attempts, refs=refs)
        if vote.outcome == "NOT_REPRODUCED":
            return result("REFUTED", f"Could not be reproduced under varied conditions: {tally}.",
                          attempts=vote.attempts, refs=refs)
        if vote.outcome == "FLAKY":
            return result("INCONCLUSIVE", f"Flaky under varied conditions: {tally}.",
                          attempts=vote.attempts, refs=refs)
        return result("INCONCLUSIVE", f"Too few replays could run to decide: {tally}.",
                      attempts=vote.attempts, refs=refs)
