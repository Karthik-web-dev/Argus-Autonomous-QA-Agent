from .common import define_check

# Adds the same item twice, so quantities go above one. Line-item and total rules
# (the invariant oracle's line-item-sum) can only catch a total that ignores
# quantity once some line has a quantity of two.
CHECK = define_check(
    id="data-repeat-add",
    title="Add the same item twice",
    category="lists",
    family="add_button",
    action="click",
    value=None,
    expected="Adding the same item twice counts it twice, and every total reflects the quantity.",
    flow="repeat_add",
)
