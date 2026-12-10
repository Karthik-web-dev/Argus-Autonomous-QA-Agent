from .common import define_check

CHECK = define_check(
    id="list-keyboard-navigation",
    title="Keyboard list navigation",
    category="lists",
    family="control",
    action="assert_keyboard_operable",
    value=None,
    expected="The control can be reached with the keyboard, and Enter works like a click.",
)
