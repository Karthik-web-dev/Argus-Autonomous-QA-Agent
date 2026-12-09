from .common import define_check

CHECK = define_check(
    id="list-long-item-name",
    title="Long item names",
    category="lists",
    family="form",
    action="assert_long_name_layout",
    value=None,
    expected="A long item name wraps or truncates; it never pushes the row's actions out of reach.",
    flow="long_name",
)

