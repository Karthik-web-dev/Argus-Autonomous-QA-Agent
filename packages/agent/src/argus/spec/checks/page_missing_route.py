from .common import define_check

CHECK = define_check(
    id="page-missing-route",
    title="Missing pages explain themselves",
    category="lists",
    family="any",
    action="assert_missing_page_explained",
    value=None,
    expected="Opening an address that does not exist shows a page that says it was not found.",
)
