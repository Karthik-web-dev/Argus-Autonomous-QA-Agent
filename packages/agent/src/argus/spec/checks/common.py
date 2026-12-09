"""Small shared factory; individual checks live in their own modules."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from urllib.parse import quote

from argus_contracts.models import ElementCatalogEntry, Step, TestCase


@dataclass(frozen=True)
class Check:
    id: str
    title: str
    category: str
    family: str
    action: str
    value: str | None
    expected: str
    flow: str | None
    condition: Callable[[Sequence[ElementCatalogEntry]], bool]
    targets: Callable[[Sequence[ElementCatalogEntry]], list[ElementCatalogEntry]]
    build: Callable[[Sequence[ElementCatalogEntry], ElementCatalogEntry], TestCase]


_ROLES = {
    "form": {"textbox", "searchbox"},
    "required": {"textbox", "searchbox"},
    "email": {"textbox", "searchbox"},
    "password": {"textbox"},
    "numeric": {"spinbutton"},
    "submit": {"button"},
    "list": {"button", "link", "option"},
    # Links whose name suggests private content ("My account", "Settings", ...).
    "private_link": {"link"},
    # Buttons that add an item ("Add to basket", "Add Oat Milk to cart", "Add").
    "add_button": {"button"},
    # Free-text inputs, where injected markup or SQL-shaped text would be stored or echoed.
    "text_input": {"textbox", "searchbox"},
    "any": None,
}
_SUBMIT_WORDS = ("submit", "save", "create", "publish", "register", "comment", "post")
_PRIVATE_LINK = re.compile(
    r"\b(my\s+\w+|account|profile|settings|dashboard|admin|billing|orders?)\b", re.IGNORECASE)
# Signs that an app has accounts at all; without one, guessing /account is noise.
_ACCOUNT_HINT = re.compile(
    r"\b(sign\s*in|log\s*in|login|sign\s*up|register|log\s*out|sign\s*out|my\s+\w+|account|profile)\b",
    re.IGNORECASE)
_ADD_BUTTON = re.compile(r"^\s*(\+\s*)?add\b(?!.*\b(comment|note|filter|field|row|column|user|member|tag)\b)",
                         re.IGNORECASE)
_TEXT_FIELD_TYPES = {"text", "textarea", "search"}
# Plausible values for the other fields of a form, so the browser lets it submit.
_SIBLING_VALUES = {"email": "argus+{{unique}}@example.test", "password": "Argus-Test-Passw0rd!",
                   "url": "https://example.test/", "tel": "5550100", "date": "2026-01-01"}
_NON_FILLABLE_TYPES = {"button", "checkbox", "color", "file", "hidden", "image", "radio", "range", "reset", "select", "submit"}
_PAGE_CHECKS = {"assert_no_broken_images", "assert_internal_links", "assert_no_console_errors",
                "assert_empty_state", "assert_no_text_overflow", "assert_pagination_boundaries",
                "assert_protected_route", "assert_idor_isolation", "assert_no_open_redirect"}
# Controls whose click changes saved state without destroying anything (for the CSRF check).
_STATE_CHANGE = re.compile(r"\b(favou?rite|like|bookmark|follow|subscribe|star|vote|save|add)\b", re.IGNORECASE)


def define_check(
    *, id: str, title: str, category: str, family: str,
    action: str, value: str | None, expected: str, flow: str | None = None,
) -> Check:
    if family not in _ROLES:
        raise ValueError(f"unknown check element family: {family}")

    def candidates(elements: Sequence[ElementCatalogEntry]) -> list[ElementCatalogEntry]:
        allowed = _ROLES[family]
        return sorted(
            (element for element in elements if element.visible and element.enabled and
             (allowed is None or element.role.casefold() in allowed
              or (family == "numeric" and element.state.get("field_type") == "number")) and
             (family not in {"form", "required", "email", "password"}
              or element.state.get("field_type") not in _NON_FILLABLE_TYPES) and
             (family != "required" or element.state.get("required") is True) and
             (family != "email" or element.state.get("field_type") == "email") and
             (family != "password" or element.state.get("field_type") == "password") and
             (family != "numeric" or element.role.casefold() == "spinbutton"
              or element.state.get("field_type") == "number") and
             (id not in {"form-negative-number", "form-negative-zero"}
              or _number(element.state.get("min_value")) is not None
              and _number(element.state.get("min_value")) >= 0) and
             (id != "form-decimal-integer"
              or element.state.get("field_type") == "number"
              and element.state.get("step_value", "1") == "1") and
             (id != "list-sort-stability" or element.state.get("sort_control") is True) and
             (family != "private_link" or bool(_PRIVATE_LINK.search(element.name))) and
             (flow != "csrf" or (element.role.casefold() == "button"
                                 and bool(_STATE_CHANGE.search(element.name)))) and
             (family != "add_button" or bool(_ADD_BUTTON.search(element.name))) and
             (family != "text_input" or (element.state.get("field_type") in _TEXT_FIELD_TYPES
                                         or "field_type" not in element.state)
              and not element.state.get("readonly")) and
             (flow != "stored_payload" or _submit_for(elements, element) is not None) and
             (flow != "saved_text" or _shows_saved_text(elements, element)) and
             (flow != "keep_on_error" or _submit_for(elements, element) is not None
              and bool(_text_mates(elements, element))) and
             (flow != "all_errors" or _submit_for(elements, element) is not None
              and sum(1 for mate in elements if mate.form_group == element.form_group and mate.visible
                      and mate.state.get("required") is True) >= 2) and
             (flow != "optional" or _is_optional_field(elements, element)) and
             (flow != "filter_zero" or _is_search_field(element)) and
             (family != "submit" or any(word in element.name.casefold()
                                        for word in ("submit", "save", "create", "publish", "register", "comment", "post"))) and
             (flow not in {"throttled", "offline"} or any(
                 control.visible and control.enabled and control.role.casefold() == "button"
                 and control.form_group == element.form_group
                 and any(word in control.name.casefold()
                         for word in ("submit", "save", "create", "publish", "register", "comment", "post"))
                 for control in elements))),
            key=lambda item: (item.form_group or "", item.role, item.name.casefold(), item.id),
        )

    def condition(elements: Sequence[ElementCatalogEntry]) -> bool:
        if id == "list-pagination-boundary":
            names = [element.name.casefold() for element in elements if element.visible and element.enabled]
            has_first = any("first" in name for name in names)
            has_last = any("last" in name for name in names)
            return has_first and has_last and bool(candidates(elements))
        if flow == "protected_route" and not any(
                element.visible and (_ACCOUNT_HINT.search(element.name)
                                     or element.state.get("field_type") == "password")
                for element in elements):
            return False
        return bool(candidates(elements))

    def targets(elements: Sequence[ElementCatalogEntry]) -> list[ElementCatalogEntry]:
        found = candidates(elements)
        # Page-level checks run once, whatever element anchors them.
        if action in _PAGE_CHECKS or action == "assert_named_control" or flow in {"protected_route", "query_payload", "repeat_add"}:
            return found[:1]
        return _spread_across_forms(found)

    def build(elements: Sequence[ElementCatalogEntry], target: ElementCatalogEntry) -> TestCase:
        if target not in candidates(elements):
            raise ValueError(f"{target.id!r} does not satisfy check {id!r}")
        step_value = value if action in {"fill", "goto", "assert", "press"} else None
        locator = "" if action in _PAGE_CHECKS else target.semantic_locator
        steps = [Step(action=action, locator=locator, value=step_value)]
        if flow == "protected_route":
            steps = [Step(action="goto", value=value or "/account"),
                     Step(action="wait", timeout_ms=250), Step(action="assert_protected_route")]
        elif flow == "protected_link":
            # Follow the app's own "My account"-style link while logged out.
            steps = [Step(action="click", locator=target.semantic_locator),
                     Step(action="wait", timeout_ms=300), Step(action="assert_protected_route")]
        elif flow == "csrf":
            # Make the app send one real state-changing request, then replay it cross-site.
            steps = [Step(action="click", locator=target.semantic_locator),
                     Step(action="wait", timeout_ms=500), Step(action="assert_csrf_protected")]
        elif flow == "session_expiry":
            # Sign in with throwaway data, then sign out and reuse the old session cookie.
            steps = [*_sibling_fills(elements, target),
                     Step(action="fill", locator=target.semantic_locator, value=value or "")]
            submit = _submit_for(elements, target)
            steps.append(Step(action="click", locator=submit.semantic_locator) if submit is not None
                         else Step(action="press", locator=target.semantic_locator, value="Enter"))
            steps += [Step(action="wait", timeout_ms=600), Step(action="assert_session_invalidated")]
        elif flow == "query_payload":
            query = "&".join(f"{name}={quote(value or '')}" for name in ("q", "search", "query", "s"))
            steps = [Step(action="goto", value=f"?{query}"),
                     Step(action="wait", timeout_ms=300), Step(action="assert_no_unsafe_markup")]
        elif flow in {"stored_payload", "submit_payload"}:
            # Fill the rest of the form plausibly so the browser lets it submit, then send it.
            steps = [*_sibling_fills(elements, target),
                     Step(action="fill", locator=target.semantic_locator, value=value or "")]
            submit = _submit_for(elements, target)
            steps.append(Step(action="click", locator=submit.semantic_locator) if submit is not None
                         else Step(action="press", locator=target.semantic_locator, value="Enter"))
            steps.append(Step(action="wait", timeout_ms=500))
            if flow == "stored_payload":
                # Stored means it survives a reload and is rendered again from the server.
                steps += [Step(action="reload"), Step(action="wait", timeout_ms=400),
                          Step(action="assert_no_unsafe_markup")]
        elif flow == "repeat_add":
            steps = [Step(action="click", locator=target.semantic_locator), Step(action="wait", timeout_ms=400),
                     Step(action="click", locator=target.semantic_locator), Step(action="wait", timeout_ms=500)]
        elif flow == "empty_action":
            steps = [Step(action="assert_empty_action_rejected", locator=target.semantic_locator)]
        elif flow == "sort_stability":
            steps = [Step(action="assert_sort_stability", locator=target.semantic_locator)]
        elif flow == "filter_zero":
            steps = [Step(action="fill", locator=target.semantic_locator, value=value or ""),
                     Step(action="press", locator=target.semantic_locator, value="Enter"),
                     Step(action="wait", timeout_ms=250), Step(action="assert_empty_state")]
        elif flow in {"malformed_filter", "whitespace_filter"}:
            steps = [Step(action="fill", locator=target.semantic_locator, value=value or ""),
                     Step(action="press", locator=target.semantic_locator, value="Enter"),
                     Step(action="wait", timeout_ms=250), Step(action="assert_no_new_console_errors")]
        elif flow == "rejected":
            # Submit the bad value for real (the other fields valid) and judge what the app
            # does with it: refused, or saved with an error shown, passes; saved silently fails.
            submit = _submit_for(elements, target) or _any_button_for(elements, target)
            steps = [*_sibling_fills(elements, target),
                     Step(action="fill", locator=target.semantic_locator, value=value or ""),
                     Step(action="assert_input_rejected", locator=target.semantic_locator,
                          value=submit.semantic_locator if submit is not None else None)]
        elif flow == "saved_text":
            # Save text the app should keep exactly, then look for it on the page.
            submit = _submit_for(elements, target)
            steps = [*_sibling_fills(elements, target),
                     Step(action="fill", locator=target.semantic_locator, value=value or ""),
                     Step(action="click", locator=submit.semantic_locator if submit is not None else ""),
                     Step(action="wait", timeout_ms=600),
                     Step(action="assert_text_preserved", value=value or "")]
        elif flow == "keep_on_error":
            # Valid values everywhere except the target, which holds a value the server
            # (not the browser) should refuse; after the refusal the valid values must remain.
            submit = _submit_for(elements, target)
            steps = [*_sibling_fills(elements, target),
                     Step(action="fill", locator=target.semantic_locator, value=value or ""),
                     Step(action="assert_inputs_kept", locator=target.semantic_locator,
                          value=submit.semantic_locator if submit is not None else None)]
        elif flow == "all_errors":
            submit = _submit_for(elements, target)
            steps = [Step(action="assert_all_errors_shown", locator=target.semantic_locator,
                          value=submit.semantic_locator if submit is not None else None)]
        elif flow == "optional":
            submit = _submit_for(elements, target)
            steps = [*_sibling_fills(elements, target),
                     Step(action="fill", locator=target.semantic_locator, value=""),
                     Step(action="assert_optional_submits", locator=target.semantic_locator,
                          value=submit.semantic_locator if submit is not None else None)]
        elif flow == "invalid":
            # Fill the other fields validly, so only the target can block the submission.
            steps = [*_sibling_fills(elements, target),
                     Step(action="fill", locator=target.semantic_locator, value=value or "")]
            submit = next((element for element in elements
                           if element.visible and element.enabled and element.role.casefold() == "button"
                           and element.form_group == target.form_group
                           and any(word in element.name.casefold()
                                   for word in ("submit", "save", "create", "publish", "register", "comment", "post"))), None)
            if submit is not None:
                steps.append(Step(action="click", locator=submit.semantic_locator))
            steps.append(Step(action="assert_invalid", locator=target.semantic_locator))
        elif flow == "password":
            steps = [Step(action="fill", locator=target.semantic_locator, value=value or ""),
                     Step(action="assert_password_masked", locator=target.semantic_locator)]
        elif flow == "length":
            raw_length = len(value or "")
            max_length = target.state.get("max_length")
            expected_length = min(raw_length, max_length) if isinstance(max_length, int) and max_length >= 0 else raw_length
            steps = [Step(action="type_text", locator=target.semantic_locator, value=value or ""),
                     Step(action="assert_value_length", locator=target.semantic_locator,
                          value=str(expected_length))]
        elif flow == "preserve":
            steps = [Step(action="fill", locator=target.semantic_locator, value=value or ""),
                     Step(action="assert_input_value", locator=target.semantic_locator, value=value or "")]
        elif flow == "payload":
            steps = [Step(action="fill", locator=target.semantic_locator, value=value or ""),
                     Step(action="press", locator=target.semantic_locator, value="Enter"),
                     Step(action="wait", timeout_ms=250),
                     Step(action="assert_no_new_console_errors")]
            if "xss" in id:
                steps.append(Step(action="assert_no_unsafe_markup"))
        elif flow == "zero_equivalence":
            steps = [Step(action="fill", locator=target.semantic_locator, value="-0"),
                     Step(action="assert_numeric_value", locator=target.semantic_locator, value="0"),
                     Step(action="fill", locator=target.semantic_locator, value="0"),
                     Step(action="assert_numeric_value", locator=target.semantic_locator, value="0")]
        elif flow == "numeric_value":
            steps = [Step(action="fill", locator=target.semantic_locator, value=value or "0"),
                     Step(action="assert_numeric_value", locator=target.semantic_locator, value=value or "0")]
        elif flow == "numeric_boundary":
            steps = [Step(action="fill", locator=target.semantic_locator, value=value or "0"),
                     Step(action="assert_numeric_boundary", locator=target.semantic_locator),
                     Step(action="assert_no_new_console_errors")]
        elif flow == "double_submit":
            steps = [Step(action="assert_double_submit", locator=target.semantic_locator)]
        elif flow in {"back", "refresh", "keyboard"}:
            steps = [Step(action="fill", locator=target.semantic_locator, value="Argus test input")]
            if flow != "back":
                steps = [Step(action="fill", locator=target.semantic_locator, value=_plausible_value(target))]
            if flow == "back":
                steps.append(Step(action="assert_back_mid_flow", locator=target.semantic_locator,
                                   value="Argus test input"))
            elif flow == "refresh":
                submit = next((element for element in elements
                               if element.visible and element.enabled and element.role.casefold() == "button"
                               and element.form_group == target.form_group
                               and any(word in element.name.casefold()
                                       for word in ("submit", "save", "create", "publish", "register", "comment", "post"))), None)
                # A page that says it saved a draft must still have it after a refresh.
                steps = [*_sibling_fills(elements, target), *steps,
                         Step(action="assert_draft_kept", locator=target.semantic_locator,
                              value=_plausible_value(target))]
                if submit is not None:
                    steps.append(Step(action="click", locator=submit.semantic_locator))
                steps.append(Step(action="assert_refresh_mid_flow", locator=target.semantic_locator))
            else:
                # Fill the rest of the form validly first, so only the keyboard decides
                # whether it submits (an empty required field would block it anyway).
                steps = [*_sibling_fills(elements, target), *steps]
                steps.extend(Step(action="press", value="Tab") for _ in range(_tabs_to_submit(elements, target)))
                steps.append(Step(action="press", value="Enter"))
                steps.append(Step(action="assert_keyboard_submit"))
        elif flow == "mobile":
            steps = [Step(action="set_viewport", value="375x667"),
                     Step(action="fill", locator=target.semantic_locator, value="Argus mobile test input"),
                     Step(action="assert_mobile_layout", locator=target.semantic_locator)]
        elif flow in {"throttled", "offline"}:
            submit = next((element for element in elements
                           if element.visible and element.enabled and element.role.casefold() == "button"
                           and element.form_group == target.form_group
                           and any(word in element.name.casefold()
                                   for word in ("submit", "save", "create", "publish", "register", "comment", "post"))), None)
            if submit is not None:
                setup = Step(action="throttle_network", value="3g") if flow == "throttled" else Step(action="set_offline", value="true")
                steps = [Step(action="fill", locator=target.semantic_locator, value="Argus test input")]
                if flow == "throttled":
                    steps.extend((setup, Step(action="click", locator=submit.semantic_locator)))
                else:
                    steps.extend((setup, Step(action="click", locator=submit.semantic_locator),
                                  Step(action="wait", timeout_ms=1000)))
                if flow == "offline":
                    steps.append(Step(action="set_offline", value="false"))
        return TestCase(
            id=f"playbook-{id}-{target.id}",
            journey=title,
            description=(f"Open {value or '/account'} while logged out and check no private content is shown."
                         if flow == "protected_route"
                         else f"Check {title.lower()} for {target.role} {target.name!r}."),
            steps=steps,
            expected=expected,
            category="security" if category == "security" else "edge_case",
            source="playbook",
        )

    return Check(id, title, category, family, action, value, expected, flow,
                 condition, targets, build)


def _submit_for(elements: Sequence[ElementCatalogEntry], target: ElementCatalogEntry) -> ElementCatalogEntry | None:
    """The submit-like button in the same form as ``target`` (None outside a form)."""
    if target.form_group is None:
        return None
    return next((element for element in elements
                 if element.visible and element.enabled and element.role.casefold() == "button"
                 and element.form_group == target.form_group
                 and any(word in element.name.casefold() for word in _SUBMIT_WORDS)), None)


def _any_button_for(elements: Sequence[ElementCatalogEntry], target: ElementCatalogEntry) -> ElementCatalogEntry | None:
    """Any button in the same form as ``target`` ("Add to basket", "Subscribe", ...)."""
    if target.form_group is None:
        return None
    return next((element for element in elements
                 if element.visible and element.enabled and element.role.casefold() == "button"
                 and element.form_group == target.form_group), None)


def _shows_saved_text(elements: Sequence[ElementCatalogEntry], target: ElementCatalogEntry) -> bool:
    """A single-line text field in a form that creates or saves something, so what is typed
    is likely shown back (a title, a name). Not search, email, password or long text."""
    field_type = str(target.state.get("field_type") or "text")
    return (target.role.casefold() == "textbox" and field_type == "text"
            and not _is_search_field(target) and _submit_for(elements, target) is not None)


def _tabs_to_submit(elements: Sequence[ElementCatalogEntry], target: ElementCatalogEntry) -> int:
    """Tab presses from ``target`` to its form's submit button (catalog order is DOM order).

    Zero (press Enter in the field itself, which submits a form natively) when no submit
    button follows it. Counting every control in the form overshoots by one, landing on
    whatever comes next: in a dialog, its Close button."""
    if target.form_group is None:
        return 0
    group = [element for element in elements if element.visible and element.enabled
             and element.form_group == target.form_group]
    if target not in group:
        return 0
    start = group.index(target)
    submit = next((index for index, element in enumerate(group[start + 1:], start + 1)
                   if element.role.casefold() == "button"
                   and any(word in element.name.casefold() for word in _SUBMIT_WORDS + ("continue", "sign in", "log in", "send"))),
                  None)
    return 0 if submit is None else submit - start


def _plausible_value(element: ElementCatalogEntry) -> str:
    """A value this field's type accepts, as the sibling fills use."""
    field_type = str(element.state.get("field_type") or "text")
    if element.role.casefold() == "spinbutton" or field_type == "number":
        return str(element.state.get("min_value") or "1")
    value = _SIBLING_VALUES.get(field_type, "Argus security check")
    max_length = element.state.get("max_length")
    if isinstance(max_length, int) and max_length > 0 and "{{" not in value:
        value = value[:max_length]
    return value


def _text_mates(elements: Sequence[ElementCatalogEntry], target: ElementCatalogEntry) -> list[ElementCatalogEntry]:
    """Other visible text fields (not passwords) in the target's form."""
    if target.form_group is None:
        return []
    return [element for element in elements
            if element is not target and element.form_group == target.form_group and element.visible
            and element.role.casefold() in {"textbox", "searchbox"}
            and str(element.state.get("field_type") or "text") not in {*_NON_FILLABLE_TYPES, "password"}]


def _is_optional_field(elements: Sequence[ElementCatalogEntry], target: ElementCatalogEntry) -> bool:
    """A text field the form does not require, in a form that has a submit button and
    does require something else (so leaving it empty is a real choice)."""
    return (target.role.casefold() == "textbox" and not target.state.get("required")
            and not _is_search_field(target)
            and str(target.state.get("field_type") or "text") not in {*_NON_FILLABLE_TYPES, "password"}
            and _submit_for(elements, target) is not None
            and any(element.form_group == target.form_group and element.visible
                    and element.state.get("required") is True for element in elements))


def _sibling_fills(elements: Sequence[ElementCatalogEntry], target: ElementCatalogEntry) -> list[Step]:
    """Fill the target's form-mates with plausible values (selects and checkboxes keep defaults)."""
    if target.form_group is None:
        return []
    steps = []
    for element in elements:
        field_type = str(element.state.get("field_type") or "text")
        if (element is target or element.form_group != target.form_group or not element.visible
                or not element.enabled or element.state.get("readonly")
                or element.role.casefold() not in {"textbox", "searchbox", "spinbutton"}
                or field_type in _NON_FILLABLE_TYPES):
            continue
        steps.append(Step(action="fill", locator=element.semantic_locator, value=_plausible_value(element)))
    return steps


_SEARCH_WORDS = re.compile(r"\b(search|filter|find|query|lookup)\b", re.IGNORECASE)


def _spread_across_forms(found: list[ElementCatalogEntry]) -> list[ElementCatalogEntry]:
    """Order targets one per form in turn, so a per-check cap reaches every form.

    Without this, two fields of one large form take both slots and a separate search
    box (often the field that echoes its input back) is never tried."""
    groups: dict[str, list[ElementCatalogEntry]] = {}
    for element in found:
        groups.setdefault(element.form_group or "", []).append(element)
    ordered: list[ElementCatalogEntry] = []
    for rank in range(max((len(group) for group in groups.values()), default=0)):
        ordered.extend(group[rank] for group in groups.values() if rank < len(group))
    return ordered


def _is_search_field(element: ElementCatalogEntry) -> bool:
    """A search/filter box, not an ordinary form field such as Email or Full name."""
    if element.role.casefold() == "searchbox" or element.state.get("field_type") == "search":
        return True
    text = " ".join(str(part) for part in (element.name, element.state.get("placeholder") or ""))
    return bool(_SEARCH_WORDS.search(text))


def _number(value: object) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
