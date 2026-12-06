from argus.spec.grounding import split_grounded
from argus_contracts.models import Step, TestCase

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


def test_coverage_ignores_journeys_for_pages_the_app_does_not_have():
    """A vague description can make the parser plan journeys for another app; those are never
    tested, so they must not count against route or journey coverage."""
    from argus.graph.build import _state_coverage_report
    from argus_contracts.models import AppGraph, AppGraphNode, Spec, Step, TestCase

    graph = AppGraph(adjacency={}, nodes=[
        AppGraphNode(id="home", url="http://app.test/", signature="h", captured=True),
        AppGraphNode(id="kb", url="http://app.test/kb", signature="k", captured=True)])
    invented = TestCase(id="J1", journey="Create an article", description="d",
                        steps=[Step(action="goto", value="/articles/new")])
    real = TestCase(id="J2", journey="Read the knowledge base", description="d",
                    steps=[Step(action="goto", value="/kb")])
    report = _state_coverage_report(app_graph=graph, spec=Spec(description="test the site", journeys=[invented, real]),
                                    target_url="http://app.test/", description="test the site")
    assert report.spec_journey.total == 1
    assert "/articles/new" not in report.route.denominator_items

    kept = _state_coverage_report(app_graph=graph, spec=Spec(description="d", journeys=[invented, real]),
                                  target_url="http://app.test/", explicit_journeys=True)
    assert kept.spec_journey.total == 2  # journeys the user wrote always count
