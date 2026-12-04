from .common import define_check

# Follows the app's own private-looking links ("My account", "Settings", ...) while
# logged out, so it tests real routes instead of guessing paths.
CHECK = define_check(
    id="security-protected-link",
    title="Logged-out private link",
    category="security",
    family="private_link",
    action="click",
    value=None,
    expected="A logged-out visitor who opens a private page is asked to sign in or refused; "
             "no private data is shown.",
    flow="protected_link",
)
