from .common import define_check

CHECK = define_check(
    id="list-sort-direction",
    title="Sort direction toggle",
    category="lists",
    family="sort",
    action="assert_sort_order",
    value=None,
    expected='Choosing a sort option such as "Newest first" puts the list in that order.',
    flow="sort_order",
)

