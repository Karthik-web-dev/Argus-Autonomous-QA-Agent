from .common import define_check

CHECK = define_check(
    id="list-refresh",
    title="Refresh list state",
    category="lists",
    family="list",
    action="assert_refresh_consistent",
    value=None,
    expected="Reloading the page shows the same items in the same order.",
)
