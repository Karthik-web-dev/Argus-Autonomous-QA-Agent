from .common import define_check

CHECK = define_check(
    id="form-whitespace-only",
    title="Whitespace-only input",
    category="forms",
    family="required",
    action="fill",
    value="{{whitespace}}",  # spaces and a tab; a literal would be trimmed when the case is built
    expected="A required field holding only spaces is refused, not saved as if it were filled in.",
    flow="rejected",
)

