from .common import define_check

# A judgment check: whether an empty basket, list or form may be saved is the app's own
# rule, so the finding goes to the Red Team, which reads it against the app description.
CHECK = define_check(
    id="form-empty-action",
    title="Action on an empty state",
    category="forms",
    family="submit",
    action="assert_empty_action_rejected",
    value=None,
    expected=("With nothing in it (an empty basket or list), the action is disabled or refused "
              "instead of saving an empty record."),
    flow="empty_action",
)
