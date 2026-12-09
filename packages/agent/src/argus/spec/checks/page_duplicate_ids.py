from .common import define_check

CHECK = define_check(
    id="page-duplicate-ids",
    title="Unique element ids",
    category="data-integrity",
    family="any",
    action="assert_unique_ids",
    value=None,
    expected="Every element id on the page is unique, so labels and ARIA references reach the right element.",
)
