from .common import define_check

CHECK = define_check(
    id="form-preserve-valid-input",
    title="Preserve input after validation error",
    category="forms",
    family="email",
    action="fill",
    value="argus@localhost",  # passes the browser's email check; a server wanting a dotted domain refuses it
    expected="When the server refuses one field, the other, valid fields keep their values.",
    flow="keep_on_error",
)

