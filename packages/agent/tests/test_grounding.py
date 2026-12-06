from argus_contracts.models import Step, TestCase

from argus.spec.grounding import split_grounded

GRAPH = {"nodes": [{"url": "http://app.test/", "accessibility_snapshot": '- link "Deals":\n  - /url: /deals'},
                   {"url": "http://app.test/help", "accessibility_snapshot": ""}]}


def _case(case_id, target):
    return TestCase(id=case_id, journey=case_id, description="d", expected="ok",
                    steps=[Step(action="goto", value=target), Step(action="wait", timeout_ms=100)])


def test_invented_pages_are_dropped_and_real_ones_kept():
    cases = [_case("home", "/"), _case("help", "/help/"), _case("deals", "/deals"),
             _case("signup", "/signup"), _case("article", "/articles/x")]
    kept, dropped = split_grounded(cases, GRAPH, "http://app.test/", "test the site")
    assert [c.id for c in kept] == ["home", "help", "deals"]
    assert [c.id for c, _ in dropped] == ["signup", "article"]


def test_page_named_in_description_is_kept():
    kept, dropped = split_grounded([_case("signup", "/signup")], GRAPH, "http://app.test/",
                                   "Check that /signup creates an account")
    assert kept and not dropped


def test_nothing_explored_keeps_everything():
    kept, dropped = split_grounded([_case("signup", "/signup")], {"nodes": []}, "http://app.test/", "")
    assert kept and not dropped
