from .common import define_check

CHECK = define_check(
    id="list-stale-row-action",
    title="Action on stale list item",
    category="lists",
    family="list",
    action="assert_stale_row_action",
    value=None,
    expected="Acting on an item another tab already changed is refused or refreshed, not reported as done again.",
    flow="stale_row",
)

