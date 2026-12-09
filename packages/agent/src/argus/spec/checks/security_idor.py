from .common import define_check

# Takes object ids from the API collections the page loads and asks for each object with
# no session; an owner-bearing object in the answer is readable by any account.
CHECK = define_check(
    id="security-idor",
    title="Cross-account object access",
    category="security",
    family="any",
    action="assert_idor_isolation",
    value=None,
    expected="A user cannot read or change another account's private object.",
)
