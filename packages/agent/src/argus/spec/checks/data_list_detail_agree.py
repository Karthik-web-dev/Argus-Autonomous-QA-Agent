from .common import define_check

CHECK = define_check(
    id="data-list-detail-agree",
    title="List and detail views agree",
    category="data-integrity",
    family="list",
    action="click",
    value=None,
    expected="An item's detail page shows the same status and numbers as its row in the list.",
    flow="open_detail",
)
