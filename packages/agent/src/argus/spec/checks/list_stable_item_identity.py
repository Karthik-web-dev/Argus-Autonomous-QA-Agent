from .common import define_check

CHECK = define_check(
    id="list-stable-item-identity",
    title="Stable identity after sorting",
    category="lists",
    family="sort",
    action="assert_row_identity",
    value=None,
    expected="After sorting, each row keeps its own links and buttons.",
    flow="row_identity",
)
