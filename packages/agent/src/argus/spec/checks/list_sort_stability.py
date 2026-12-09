from .common import define_check

CHECK = define_check(
    id="list-sort-stability",
    title="Sort stability",
    category="lists",
    family="sort",
    action="assert_sort_stability",
    value=None,
    expected="The same sort on the same items gives the same order every time, ties included.",
    flow="sort_stability",
)

