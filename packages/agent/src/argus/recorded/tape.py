"""Recorded model answers for a whole run, and how a new request finds its answer.

A live run never repeats a request exactly: workers finish in a different order, and evidence
holds run ids, times and random test data. So a request is split into *questions* (one
explorer decision, one finding to review, one step to bind) and each is looked up by what
identifies it. Two findings reviewed together when recording can be reviewed apart later.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from argus.models import ModelSettings, Prompt
    from argus.safety.budget import BudgetPolicy

logger = logging.getLogger("argus.recorded")

FORMAT = 1
#: A longer wait while recording was the provider's rate limit, not the model thinking.
MAX_WAIT_SECONDS = 10.0
Mode = Literal["record", "extend", "play"]


class MissingAnswer(RuntimeError):
    """Nothing was recorded for this request. The real model is never asked instead."""


class RecordedFailure(RuntimeError):
    """The model call failed when the run was recorded, so it fails the same way now."""


# ------------------------------------------------------------------ requests -> questions

#: Values that differ between two runs of the same thing.
_VOLATILE = (
    (re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:?\d\d)?"), "<time>"),
    (re.compile(r"(?i)\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b"), "<id>"),
    (re.compile(r"(?i)[0-9a-f]{16,}"), "<id>"),
    (re.compile(r"(?i)\b(localhost|127\.0\.0\.1):\d+"), r"\1"),
)


def normalise(text: str) -> str:
    for pattern, replacement in _VOLATILE:
        text = pattern.sub(replacement, text)
    return re.sub(r"\s+", " ", text).strip()


def _digest(*parts: Any) -> str:
    text = json.dumps([normalise(str(part)) for part in parts], ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()[:20]


@dataclass(frozen=True)
class Question:
    """One thing a request asks. ``near`` is a looser key, tried when ``key`` has no answer."""

    key: str
    label: str
    near: str = ""
    #: Where its answer goes in the response: an item id, or a step index with its allowed ids.
    place: Any = None


def purpose_of(schema: dict[str, Any]) -> str:
    """Which agent is asking, read from the answer it wants."""
    fields = set(schema.get("properties", {}))
    for purpose, wanted in (("spec parser", {"journeys", "claims"}), ("binder", {"bindings"}),
                            ("explorer", {"element_id", "rationale"}), ("red team", {"reviews"}),
                            ("red team", {"verdict", "reason"}), ("reporter", {"title", "summary"})):
        if wanted <= fields:
            return purpose
    return str(schema.get("title") or "other")


_REVIEW = re.compile(r"(?:item_id: (\S+)\n)?Specification claim:\n(.*?)\n+Evidence bundle:\n<<<evidence>>>\n"
                     r"(.*?)\n<<<end_evidence>>>", re.DOTALL)
_STEP = re.compile(r"step (\d+) of")
_URL = re.compile(r"Current URL: (\S+)")


def questions_in(purpose: str, prompt: Prompt) -> list[Question]:
    text = prompt if isinstance(prompt, str) else json.dumps(prompt, sort_keys=True)
    if purpose == "red team":
        found = []
        for item_id, claim, bundle in _REVIEW.findall(text):
            evidence = json.loads(bundle)
            actual = str(evidence.get("actual") or "")
            # A finding's id is derived from its symptom, so it is the same in every run.
            found.append(Question(_digest(claim, evidence.get("finding_id") or actual),
                                  f"review of {actual[:100]!r}", place=item_id or None))
        if found:
            return found
    elif purpose == "binder":
        return [Question(_digest(step["action"], step["abstract_target"]),
                         f"control for {step['action']} {step['abstract_target']!r}",
                         place=(step["step_index"], tuple(step["compatible_element_ids"])))
                for step in json.loads(text)["steps"]]
    elif purpose == "explorer":
        step, url = _STEP.search(text), _URL.search(text)
        if step and url:
            return [Question(_digest(text), f"step {step.group(1)} on {url.group(1)}",
                             near=_digest(step.group(1), url.group(1)))]
    return [Question(_digest(text), normalise(text)[:80])]


def split_answer(purpose: str, questions: list[Question], response: dict[str, Any]) -> list[Any]:
    """The part of a response that answers each question; None where the model gave none."""
    if purpose == "binder":
        chosen = {item["step_index"]: item["element_id"] for item in response["bindings"]}
        return [chosen.get(question.place[0]) for question in questions]
    if purpose == "red team" and "reviews" in response:
        reviews = {str(item["item_id"]): {key: value for key, value in item.items() if key != "item_id"}
                   for item in response["reviews"]}
        return [reviews.get(question.place) for question in questions]
    return [response]


def join_answers(purpose: str, answered: list[tuple[Question, Any]], schema: dict[str, Any]) -> dict[str, Any]:
    if purpose == "binder":
        return {"bindings": [{"step_index": question.place[0], "element_id": answer}
                             for question, answer in answered if answer is not None]}
    if purpose == "red team" and "reviews" in schema["properties"]:
        return {"reviews": [{"item_id": question.place, **answer}
                            for question, answer in answered if answer is not None]}
    return answered[0][1]


def _fits(purpose: str, question: Question, answer: Any, schema: dict[str, Any]) -> bool:
    """Whether a recorded answer still makes sense for today's page and schema."""
    if answer is None or purpose == "red team":
        return True
    if purpose == "binder":
        return answer in question.place[1]
    from argus.models import MalformedModelResponse, ModelGateway

    try:
        ModelGateway._validate(answer, schema)
    except MalformedModelResponse:
        return False
    return True


# ------------------------------------------------------------------------------- the tape


@dataclass(frozen=True)
class CallUsage:
    tier: str
    provider: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


@dataclass
class Tape:
    """The answers of one recorded run. Shared by every worker of the run that uses it."""

    header: dict[str, Any]
    mode: Mode
    calls: list[dict[str, Any]] = field(default_factory=list)
    #: Multiplies the recorded waits: 1 plays at the recorded pace, 0 does not wait.
    speed: float = 1.0
    missing: list[str] = field(default_factory=list)
    #: Questions matched by step and page because the page text differed slightly.
    near_matches: int = 0
    #: Called after each missing answer, so a finished or stopped run says what it lacked.
    on_missing: Callable[[], None] | None = None
    _used: set[tuple[int, int]] = field(default_factory=set, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def playing(self) -> bool:
        return self.mode == "play"

    async def answer(self, *, tier: str, prompt: Prompt, schema: dict[str, Any],
                     ask: Callable[[], Awaitable[tuple[dict[str, Any], CallUsage]]],
                     on_usage: Callable[[CallUsage], None]) -> dict[str, Any]:
        """Answer a request from the tape, or (not when playing) ask the model and record it."""
        purpose = purpose_of(schema)
        questions = questions_in(purpose, prompt)
        if self.mode == "record":
            return await self._ask(purpose, tier, questions, ask)
        with self._lock:
            found = {index: place for index, question in enumerate(questions)
                     if (place := self._find(purpose, question, schema)) is not None}
            self._used.update(found.values())
        lacking = [question for index, question in enumerate(questions) if index not in found]
        if self.mode == "extend":
            if lacking:
                return await self._ask(purpose, tier, questions, ask, keep=lacking)
        else:
            await self._replay_wait(set(found.values()))
            for usage in self._usage(set(found.values())):
                on_usage(usage)
            self._note_missing(purpose, lacking)
            if not found:
                if purpose == "spec parser":
                    # It has no fallback of its own; the built-in checks still run without journeys.
                    return {"description": str(self.header.get("spec") or "Recorded run"), "journeys": [], "claims": []}
                raise MissingAnswer(f"No recorded answer for the {purpose}: {lacking[0].label}")
        entries = {index: self.calls[call]["answers"][item] for index, (call, item) in found.items()}
        if all(entry.get("failed") for entry in entries.values()):
            raise RecordedFailure(f"The {purpose} call failed when this run was recorded "
                                  f"({next(iter(entries.values()))['failed']}).")
        return join_answers(purpose, [(questions[index], json.loads(json.dumps(entry.get("answer"))))
                                      for index, entry in entries.items()], schema)

    def _find(self, purpose: str, question: Question, schema: dict[str, Any]) -> tuple[int, int] | None:
        for name, wanted in (("key", question.key), ("near", question.near)):
            if not wanted:
                continue
            places = [(call, item) for call, entry in enumerate(self.calls) if entry["purpose"] == purpose
                      for item, answer in enumerate(entry["answers"])
                      if answer.get(name) == wanted
                      and not (self.mode == "extend" and answer.get("failed"))
                      and (answer.get("failed") or _fits(purpose, question, answer.get("answer"), schema))]
            if places:
                self.near_matches += name == "near"
                # Asked twice when recording: give the answers in that order.
                return next((place for place in places if place not in self._used), places[-1])
        return None

    async def _replay_wait(self, places: set[tuple[int, int]]) -> None:
        seconds = max((self.calls[call]["seconds"] for call, _ in places), default=0.0)
        if seconds and self.speed:
            await asyncio.sleep(min(seconds, MAX_WAIT_SECONDS) * self.speed)

    def _usage(self, places: set[tuple[int, int]]) -> list[CallUsage]:
        """What the recorded calls cost, shared out when only some of their answers are used."""
        usage = []
        for call in sorted({call for call, _ in places}):
            entry = self.calls[call]
            share = sum(place[0] == call for place in places) / len(entry["answers"])
            usage.append(CallUsage(entry["tier"], entry["provider"], entry["model"],
                                   *(round(entry[name] * share)
                                     for name in ("prompt_tokens", "completion_tokens", "total_tokens"))))
        return usage

    def _note_missing(self, purpose: str, questions: list[Question]) -> None:
        for question in questions:
            logger.warning("No recorded answer for the %s: %s", purpose, question.label)
            with self._lock:
                self.missing.append(f"{purpose}: {question.label}")
        if questions and self.on_missing is not None:
            self.on_missing()

    async def _ask(self, purpose: str, tier: str, questions: list[Question],
                   ask: Callable[[], Awaitable[tuple[dict[str, Any], CallUsage]]],
                   keep: list[Question] | None = None) -> dict[str, Any]:
        from argus.models import BudgetExceeded

        started = time.monotonic()
        try:
            response, usage = await ask()
        except BudgetExceeded:
            raise
        except Exception as exc:
            # Only the kind of error: a provider's message can hold part of a key.
            self._add(purpose, CallUsage(tier, "", ""), started,
                      [(question, {"failed": type(exc).__name__}) for question in keep or questions])
            raise
        pieces = zip(questions, split_answer(purpose, questions, response), strict=True)
        self._add(purpose, usage, started, [(question, {"answer": json.loads(json.dumps(piece))})
                                            for question, piece in pieces if keep is None or question in keep])
        return response

    def _add(self, purpose: str, usage: CallUsage, started: float, answers: list[tuple[Question, dict[str, Any]]]) -> None:
        call = {"purpose": purpose, "tier": usage.tier, "provider": usage.provider, "model": usage.model,
                "seconds": round(time.monotonic() - started, 2), "prompt_tokens": usage.prompt_tokens,
                "completion_tokens": usage.completion_tokens, "total_tokens": usage.total_tokens,
                "answers": [{"key": question.key, **({"near": question.near} if question.near else {}),
                             "label": normalise(question.label), **answer} for question, answer in answers]}
        with self._lock:
            if self.mode == "extend":
                # A failure from an earlier recording is replaced by what was asked again.
                keys = {answer["key"] for answer in call["answers"]}
                for old in self.calls:
                    old["answers"] = [item for item in old["answers"] if not (item.get("failed") and item["key"] in keys)]
            self.calls.append(call)
            self._used.update((len(self.calls) - 1, item) for item in range(len(answers)))

    def unused(self) -> list[str]:
        return [f"{entry['purpose']}: {answer['label']}" for call, entry in enumerate(self.calls)
                for item, answer in enumerate(entry["answers"]) if (call, item) not in self._used]

    def failures(self) -> int:
        return sum("failed" in answer for entry in self.calls for answer in entry["answers"])

    def to_json(self) -> dict[str, Any]:
        return {"format": FORMAT, **self.header, "calls": [call for call in self.calls if call["answers"]]}

    # ---------------------------------------------------------- settings for playing it

    def model_settings(self) -> ModelSettings:
        """The recorded run's model routes, with no address or key to call."""
        from argus.models import TIERS, ModelRoute, ModelSettings

        models = self.header["models"]
        return ModelSettings(
            routes={tier: ModelRoute(**models[tier], base_url="recorded:") if tier in models
                    else ModelRoute("recorded", "") for tier in TIERS},
            explorer_tier=self.header["explorer_tier"],
            max_tokens_per_run=self.header["max_tokens"],
        )

    def budget_policy(self) -> BudgetPolicy:
        """Recorded tokens cost nothing, so only a runaway run is stopped. The token limit stays
        as recorded, because the Explorer stops early at a share of it."""
        from argus.safety.budget import BudgetPolicy

        return BudgetPolicy(max_steps=5000, max_calls=10_000, max_tokens=self.header["max_tokens"],
                            max_dollars=10_000.0, max_wall_seconds=3600.0)


# ---------------------------------------------------------------- which runs use a tape

_RUN_TAPES: dict[str, Tape] = {}


def register_run_tape(run_id: str, tape: Tape) -> None:
    _RUN_TAPES[run_id] = tape


def release_run_tape(run_id: str) -> None:
    _RUN_TAPES.pop(run_id, None)


def get_run_tape(run_id: str) -> Tape | None:
    return _RUN_TAPES.get(run_id)


def is_offline_path(path: Any) -> bool:
    """Whether ``path`` is in the folder of a recorded run, whose browsers get no internet."""
    return any(part in _RUN_TAPES for part in getattr(path, "parts", ()))
