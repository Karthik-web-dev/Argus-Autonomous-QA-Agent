from .common import define_check

CHECK = define_check(
    id="form-duplicate-submit",
    title="Rapid duplicate submit",
    category="forms",
    family="form",
    action="assert_single_submit",
    value=None,
    expected="Pressing Enter twice quickly sends the form once.",
    flow="duplicate_submit",
)
