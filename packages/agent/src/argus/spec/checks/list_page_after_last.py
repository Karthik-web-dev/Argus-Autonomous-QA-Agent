from .common import define_check

CHECK = define_check(
    id="list-page-after-last",
    title="Page beyond final result",
    category="lists",
    family="list",
    action="assert_page_beyond_last",
    value=None,
    expected="A page number past the end shows a valid page or says there is nothing there.",
    flow="page_beyond_last",
)

