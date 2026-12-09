from .common import define_check

CHECK = define_check(
    id="form-validation-order",
    title="Multiple field validation",
    category="forms",
    family="required",
    action="fill",
    value=None,
    expected="Submitting with several required fields empty marks every one of them at once, and only them.",
    flow="all_errors",
)

