from .common import define_check

CHECK = define_check(
    id="list-large-page",
    title="Large result page",
    category="lists",
    family="list",
    action="assert_large_page",
    value=None,
    expected="Asking the list for a very large page answers promptly instead of failing.",
    flow="large_page",
)

