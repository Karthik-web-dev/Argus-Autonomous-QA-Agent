from .common import define_check

CHECK = define_check(
    id="page-dead-control",
    title="Controls respond to a click",
    category="lists",
    family="any_button",
    action="assert_control_responds",
    value=None,
    expected="Clicking an enabled button does something the user can notice.",
    flow="control_responds",
)
