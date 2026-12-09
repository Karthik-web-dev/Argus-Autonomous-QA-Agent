from .common import define_check

CHECK = define_check(
    id="list-filter-resets-page",
    title="Filter resets pagination",
    category="lists",
    family="form",
    action="assert_filter_resets_page",
    value="argus",
    expected="Changing a filter starts again from the first page, so matches are shown.",
    flow="filter_resets_page",
)

