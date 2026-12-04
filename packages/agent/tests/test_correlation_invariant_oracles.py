"""B-06 oracles on synthetic evidence: each rule has positive and negative tests."""

from __future__ import annotations

import json

from argus.oracles import CorrelationOracle, Execution, InvariantOracle, evaluate
from argus.reporter.plain_language import human_title, infer_severity
from argus_contracts.models import Evidence, NetworkEvent, Step, StepEvidence, TestCase, TestResult

SHOP = "http://localhost:3101"
BEFORE = '- heading "Checkout"\n- button "Submit order"'
SUCCESS = BEFORE + "\n- paragraph: Order placed! A confirmation is on its way to your inbox."
FAILURE = BEFORE + "\n- paragraph: We could not place your order. Please try again."


def _net(method, path, status=200, *, step=1, seq=None, body=None, request=None, failed=False,
         rtype="fetch", host=SHOP):
    return NetworkEvent(
        url=f"{host}{path}", method=method, status=status, failed=failed, step_index=step,
        resource_type=rtype, response_seq=seq,
        request_body=json.dumps(request) if request is not None else None,
        response_body=json.dumps(body) if body is not None else None,
    )


def _evidence(network, snapshots=(), *, actions=("goto", "click"), expected="Order is created"):
    steps = [Step(action=action, locator="" if action == "goto" else 'role=button[name="Submit order"]',
                  value="/" if action == "goto" else None) for action in actions]
    shots = [StepEvidence(step_index=i, dom_snapshot=s) for i, s in enumerate(snapshots) if s is not None]
    return Evidence(steps=steps, expected=expected, network=network, step_evidence=shots)


def _execution(evidence: Evidence) -> Execution:
    case = TestCase(id="tc-b06", journey="Journey", description="B-06", steps=evidence.steps,
                    expected=evidence.expected or "Works")
    result = TestResult(test_id=case.id, verdict="PASS", evidence=evidence, duration_ms=1)
    return Execution(test_case=case, result=result, target_url=SHOP)


def _correlation(evidence: Evidence):
    return CorrelationOracle().evaluate(_execution(evidence))


def _invariant(network):
    return InvariantOracle().evaluate(_execution(_evidence(network, actions=("goto", "click"))))


# ====================================================================== correlation


def test_server_error_behind_a_success_message_is_reported():
    evidence = _evidence([_net("POST", "/api/orders", 500)], [BEFORE, SUCCESS])
    [finding] = _correlation(evidence)
    assert finding.oracle_id == "correlation"
    assert "success message" in finding.actual and "POST /api/orders returned HTTP 500" in finding.actual
    assert finding.affected_paths == ["/api/orders"]
    assert human_title(finding.oracle_id, finding.actual) == \
        "The page says it worked, but POST /api/orders failed (HTTP 500)"
    assert infer_severity(finding.oracle_id, finding.actual) == "P0"  # a core path (orders)


def test_an_error_page_for_a_server_error_is_consistent_not_a_bug():
    assert _correlation(_evidence([_net("POST", "/api/orders", 500)], [BEFORE, FAILURE])) == []


def test_success_message_for_a_successful_request_is_consistent():
    assert _correlation(_evidence([_net("POST", "/api/orders", 201)], [BEFORE, SUCCESS])) == []


def test_error_shown_although_the_server_succeeded_is_reported():
    evidence = _evidence([_net("POST", "/api/orders", 201)], [BEFORE, FAILURE])
    [finding] = _correlation(evidence)
    assert "showed an error" in finding.actual and "returned HTTP 201" in finding.actual
    assert human_title(finding.oracle_id, finding.actual).startswith("The page shows an error although POST")
    assert infer_severity(finding.oracle_id, finding.actual) == "P1"


def test_a_200_whose_body_reports_failure_with_an_error_message_is_correct_behaviour():
    """Like the shop's coupon endpoint: HTTP 200 with {"valid": false} and an error shown."""
    coupon = _net("POST", "/api/coupon", 200, body={"valid": False, "message": "Not recognised"})
    invalid = BEFORE + "\n- paragraph: Invalid coupon code."
    assert _correlation(_evidence([coupon], [BEFORE, invalid])) == []


def test_a_200_with_an_unreadable_body_is_not_assumed_to_be_a_success():
    assert _correlation(_evidence([_net("POST", "/api/x", 200)], [BEFORE, FAILURE])) == []


def test_silent_failure_when_a_request_fails_and_nothing_changes():
    evidence = _evidence([_net("POST", "/api/tickets", 500)], [BEFORE, BEFORE])
    [finding] = _correlation(evidence)
    assert "gave no feedback" in finding.actual
    assert human_title(finding.oracle_id, finding.actual) == "A failed action gives no feedback: POST /api/tickets"
    assert infer_severity(finding.oracle_id, finding.actual) == "P0"  # ticket creation is a core path


def test_a_request_with_no_response_and_no_ui_change_is_a_silent_failure():
    event = _net("POST", "/api/tickets", None, failed=True)
    [finding] = _correlation(_evidence([event], [BEFORE, BEFORE]))
    assert "got no response" in finding.actual


def test_a_failure_with_visible_feedback_is_not_silent():
    assert _correlation(_evidence([_net("POST", "/api/tickets", 500)], [BEFORE, FAILURE])) == []


def test_nothing_is_claimed_without_a_before_snapshot():
    evidence = _evidence([_net("POST", "/api/tickets", 500, step=0)], [BEFORE], actions=("click",))
    assert _correlation(evidence) == []


def test_a_network_failure_is_never_reported_as_success_on_error():
    """No status: it may be an aborted beacon during navigation, so only silence can be proved."""
    event = _net("POST", "/api/log", None, failed=True)
    assert _correlation(_evidence([event], [BEFORE, SUCCESS])) == []


def test_a_failure_the_test_expects_is_not_reported():
    evidence = _evidence([_net("POST", "/api/tickets", 400)], [BEFORE, BEFORE],
                         expected="Invalid input is rejected with HTTP 400")
    assert _correlation(evidence) == []


def test_requests_outside_user_actions_and_analytics_are_ignored():
    on_load = _evidence([_net("POST", "/api/orders", 500)], [BEFORE, SUCCESS], actions=("goto", "wait"))
    assert _correlation(on_load) == []
    beacon = _net("POST", "/collect", 500, host="https://www.google-analytics.com")
    assert _correlation(_evidence([beacon], [BEFORE, SUCCESS])) == []


def test_duplicate_requests_from_one_double_click_are_reported():
    pair = [_net("POST", "/api/saved-baskets", 201, request={"x": 1}) for _ in range(2)]
    evidence = _evidence(pair, [BEFORE, BEFORE], actions=("goto", "double_click"))
    [finding] = _correlation(evidence)
    assert "sent POST /api/saved-baskets 2 times" in finding.actual
    assert human_title(finding.oracle_id, finding.actual) == "One action sends POST /api/saved-baskets 2 times"
    assert infer_severity(finding.oracle_id, finding.actual) == "P2"


def test_single_different_or_idempotent_requests_are_not_duplicates():
    twice = lambda a, b: _evidence([a, b], [BEFORE, BEFORE], actions=("goto", "double_click"))  # noqa: E731
    assert _correlation(twice(_net("POST", "/api/a", 201), _net("POST", "/api/b", 201))) == []
    assert _correlation(twice(_net("POST", "/api/a", 201, request={"n": 1}),
                              _net("POST", "/api/a", 201, request={"n": 2}))) == []
    assert _correlation(twice(_net("GET", "/api/a", 200), _net("GET", "/api/a", 200))) == []
    assert _correlation(_evidence([_net("POST", "/api/a", 201)], [BEFORE, BEFORE])) == []


def test_assert_double_submit_is_left_to_the_spec_oracle():
    pair = [_net("POST", "/api/a", 201), _net("POST", "/api/a", 201)]
    evidence = _evidence(pair, [BEFORE, BEFORE], actions=("goto", "assert_double_submit"))
    assert _correlation(evidence) == []


TICKET_A = {"tickets": [{"id": 1, "subject": "Cannot reset my password"}]}
TICKET_B = {"tickets": [{"id": 2, "subject": "Need to change billing email"}]}
SCREEN_A = BEFORE + "\n- cell: Cannot reset my password"
SCREEN_B = BEFORE + "\n- cell: Need to change billing email"


def _searches(first_seq, second_seq):
    return [_net("GET", "/api/tickets?q=password", 200, seq=first_seq, body=TICKET_A),
            _net("GET", "/api/tickets?q=billing", 200, seq=second_seq, body=TICKET_B)]


def test_an_older_response_that_arrives_last_and_is_shown_is_reported():
    evidence = _evidence(_searches(2, 1), [BEFORE, SCREEN_A])
    [finding] = _correlation(evidence)
    assert "arrived out of order" in finding.actual and "older response" in finding.actual
    assert human_title(finding.oracle_id, finding.actual) == "An older response overwrites a newer one (/api/tickets)"


def test_responses_in_normal_order_are_fine():
    assert _correlation(_evidence(_searches(1, 2), [BEFORE, SCREEN_B])) == []


def test_out_of_order_arrival_is_fine_when_the_page_shows_the_latest_data():
    assert _correlation(_evidence(_searches(2, 1), [BEFORE, SCREEN_B])) == []


def test_out_of_order_needs_distinguishable_data_to_claim_staleness():
    same = [_net("GET", "/api/tickets?q=a", 200, seq=2, body=TICKET_A),
            _net("GET", "/api/tickets?q=b", 200, seq=1, body=TICKET_A)]
    assert _correlation(_evidence(same, [BEFORE, SCREEN_A])) == []


def test_old_evidence_without_the_new_fields_stays_silent():
    plain = NetworkEvent(url=f"{SHOP}/api/orders", method="POST", status=500, step_index=1)
    assert _correlation(_evidence([plain], [BEFORE, SUCCESS])) != []  # api-looking, still caught
    assert _invariant([plain]) == []  # no bodies, so nothing to cross-check


# ======================================================================== invariants


def _page(n, ids, *, pages=2, total=5, path="/api/tickets"):
    return _net("GET", f"{path}?q=&page={n}", 200, step=0,
                body={"tickets": [{"id": i} for i in ids], "page": n, "pages": pages, "total": total})


def test_duplicate_ids_within_one_list_are_reported():
    [finding] = _invariant([_net("GET", "/api/tickets", body={"tickets": [{"id": 7}, {"id": 7}, {"id": 8}]})])
    assert finding.oracle_id == "invariant" and "the id 7 2 times" in finding.actual
    assert human_title(finding.oracle_id, finding.actual) == "The same id appears twice in one list"


def test_unique_ids_are_fine():
    assert _invariant([_net("GET", "/api/tickets", body={"tickets": [{"id": 7}, {"id": 8}]})]) == []
    assert _invariant([_net("GET", "/api/tickets", body={"tickets": [{"name": "a"}, {"name": "a"}]})]) == []


def test_an_item_on_two_pages_is_reported():
    [finding] = _invariant([_page(1, [1, 2, 3]), _page(2, [3, 4, 5])])
    assert "appears on both page 1 and page 2" in finding.actual
    assert human_title(finding.oracle_id, finding.actual) == "The same item appears on two pages of a list"


def test_pages_read_while_the_total_changed_are_not_compared():
    """Another client inserted a row between the reads (total 5 -> 6), so pages legitimately shifted."""
    assert _invariant([_page(1, [1, 2, 3]), _page(2, [3, 4, 5], total=6)]) == []


def test_disjoint_pages_are_fine():
    assert _invariant([_page(1, [1, 2, 3]), _page(2, [4, 5])]) == []


def test_pages_that_shift_after_a_create_are_not_duplicates():
    created = _net("POST", "/api/tickets", 201, body={"ticket": {"id": 9}}, request={"subject": "x"})
    assert [f for f in _invariant([_page(1, [1, 2, 3]), created, _page(2, [3, 4])])
            if "both page" in f.actual] == []


def test_the_same_page_read_twice_or_different_filters_are_not_duplicates():
    assert _invariant([_page(1, [1, 2]), _page(1, [1, 2])]) == []
    other = _net("GET", "/api/tickets?q=x&page=2", body={"tickets": [{"id": 1}], "page": 2, "pages": 2, "total": 3})
    assert _invariant([_page(1, [1, 2]), other]) == []


def test_a_total_that_disagrees_with_a_single_page_is_reported():
    only_page = _net("GET", "/api/tickets?page=1", body={"tickets": [{"id": i} for i in range(5)],
                                                          "page": 1, "pages": 1, "total": 3})
    [finding] = _invariant([only_page])
    assert "reports a total of 3 but returned 5 items" in finding.actual
    assert human_title(finding.oracle_id, finding.actual) == "The list total does not match its items (/api/tickets)"


def test_consistent_totals_and_price_totals_are_fine():
    paged = _net("GET", "/api/tickets?page=1", body={"tickets": [{"id": i} for i in range(5)],
                                                      "page": 1, "pages": 3, "total": 12})
    exact = _net("GET", "/api/tickets?page=1", body={"tickets": [{"id": 1}], "page": 1, "pages": 1, "total": 1})
    cart = _net("GET", "/api/cart", body={"items": [{"slug": "a", "price": 4.5, "qty": 2}], "count": 2, "total": 9.0})
    assert _invariant([paged, exact, cart]) == []


LIST_STORIES = {"stories": [{"slug": "a"}]}


def test_a_created_item_missing_from_the_next_full_list_is_reported():
    events = [_net("GET", "/api/stories", step=0, body=LIST_STORIES),
              _net("POST", "/api/stories", 201, body={"story": {"slug": "new", "title": "New"}}),
              _net("GET", "/api/stories", body=LIST_STORIES)]
    [finding] = _invariant(events)
    assert "created slug 'new' but a later GET /api/stories does not contain it" in finding.actual
    assert human_title(finding.oracle_id, finding.actual) == "A newly created item is missing from the list (/api/stories)"
    assert infer_severity(finding.oracle_id, finding.actual) == "P1"


def test_a_created_item_that_appears_is_fine():
    shown = {"stories": [{"slug": "new"}, {"slug": "a"}]}
    events = [_net("GET", "/api/stories", step=0, body=LIST_STORIES),
              _net("POST", "/api/stories", 201, body={"story": {"slug": "new"}}),
              _net("GET", "/api/stories", body=shown)]
    assert _invariant(events) == []


def _tickets(total, *, step=0, ids=(1, 2, 3, 4, 5)):
    return _net("GET", "/api/tickets?q=&page=1", step=step,
                body={"tickets": [{"id": i} for i in ids], "page": 1, "pages": 3, "total": total})


def _create_ticket(ticket_id=2053):
    return _net("POST", "/api/tickets", 201, body={"ticket": {"id": ticket_id, "subject": "x"}},
                request={"subject": "x"})


def test_a_stale_paged_list_after_a_create_is_reported_through_its_total():
    [finding] = _invariant([_tickets(12), _create_ticket(), _tickets(12)])
    assert "still reports a total of 12 (it was 12 before): the list is stale" in finding.actual


def test_a_paged_list_whose_total_rose_by_one_is_fine():
    assert _invariant([_tickets(12), _create_ticket(), _tickets(13, ids=(2053, 1, 2, 3, 4))]) == []


def test_other_clients_creating_rows_concurrently_is_not_staleness():
    """Parallel tests share one backend: a bigger (or partial) rise than our own creates is normal."""
    assert _invariant([_tickets(12), _create_ticket(), _tickets(14)]) == []
    assert _invariant([_tickets(12), _create_ticket(2053), _create_ticket(2054), _tickets(13)]) == []


def test_a_total_that_did_not_rise_after_several_creates_is_stale():
    assert len(_invariant([_tickets(12), _create_ticket(2053), _create_ticket(2054), _tickets(12)])) == 1


def test_filtered_or_later_page_reads_do_not_trigger_the_round_trip_rule():
    filtered = _net("GET", "/api/tickets?q=zzz&page=1", body={"tickets": [], "page": 1, "pages": 1, "total": 0})
    assert _invariant([_tickets(12), _create_ticket(), filtered]) == []


def test_an_update_the_next_read_does_not_show_is_reported():
    save = _net("PATCH", "/api/tickets/2041", 200, body={"ticket": {"id": 2041, "subject": "Renamed"}},
                request={"subject": "Renamed"})
    stale = _net("GET", "/api/tickets", body={"tickets": [{"id": 2041, "subject": "Old name"}]})
    [finding] = _invariant([_net("GET", "/api/tickets", step=0, body={"tickets": []}), save, stale])
    assert "saved subject='Renamed' but a later GET /api/tickets still shows 'Old name'" in finding.actual
    fresh = _net("GET", "/api/tickets", body={"tickets": [{"id": 2041, "subject": "Renamed"}]})
    assert _invariant([save, fresh]) == []


def _list(count, extra=None):
    return _net("GET", "/api/stories", step=0, body={"stories": [{"slug": "a", "favoritesCount": count, **(extra or {})}]})


def _detail(count, extra=None):
    return _net("GET", "/api/stories/a", body={"story": {"slug": "a", "favoritesCount": count, **(extra or {})}})


def test_numbers_that_differ_between_list_and_detail_are_reported():
    [finding] = _invariant([_list(4), _detail(5)])
    assert "favoritesCount is 4 in GET /api/stories but 5 in GET /api/stories/a" in finding.actual
    assert human_title(finding.oracle_id, finding.actual) == "The same item shows different numbers in the list and its detail"


def test_matching_changed_by_a_mutation_or_non_numeric_differences_are_fine():
    assert _invariant([_list(4), _detail(4)]) == []
    favorite = _net("POST", "/api/stories/a/favorite", 200, body={"story": {"slug": "a", "favoritesCount": 5}})
    assert [f for f in _invariant([_list(4), favorite, _detail(5)]) if "favoritesCount is" in f.actual] == []
    assert _invariant([_list(4, {"title": "A"}), _detail(4, {"title": "B"})]) == []
    assert _invariant([_list(4, {"updatedAt": 1}), _detail(4, {"updatedAt": 2})]) == []


def _cart(total, **extra):
    return _net("GET", "/api/cart", body={"items": [{"name": "Oat Milk", "price": 4.5, "qty": 2}],
                                          "count": 2, "total": total, **extra})


def test_a_total_that_is_not_the_sum_of_its_lines_is_reported():
    [finding] = _invariant([_cart(4.5)])
    assert "reports a total of 4.5 but its line items add up to 9.0" in finding.actual
    assert human_title(finding.oracle_id, finding.actual) == "A total does not equal the sum of its line items (/api/cart)"
    assert infer_severity(finding.oracle_id, finding.actual) == "P1"


def test_correct_totals_and_totals_with_extra_charges_are_fine():
    assert _invariant([_cart(9.0)]) == []
    assert _invariant([_cart(4.5, discount=4.5)]) == []
    no_qty = _net("GET", "/api/cart", body={"items": [{"name": "x", "price": 4.5}], "total": 1.0})
    assert _invariant([no_qty]) == []


# ========================================================================== wiring


def test_default_evaluate_runs_the_new_oracles_with_stable_signatures():
    evidence = _evidence([_net("POST", "/api/orders", 500)], [BEFORE, SUCCESS])
    first, second = evaluate(_execution(evidence)), evaluate(_execution(evidence))
    assert {f.oracle_id for f in first} == {"correlation", "http-status"}
    assert [f.symptom_signature for f in first] == [f.symptom_signature for f in second]


def test_evidence_without_network_activity_yields_nothing():
    quiet = _evidence([], [BEFORE, BEFORE])
    assert _correlation(quiet) == [] and _invariant([]) == []
