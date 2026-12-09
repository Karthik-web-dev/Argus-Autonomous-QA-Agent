from .common import define_check

# Opens the usual sign-in and sign-out routes with ?next=<another site> and fails if the
# browser is sent there. Page-level: one case per run.
CHECK = define_check(
    id="security-open-redirect",
    title="Untrusted redirect target",
    category="security",
    family="any",
    action="assert_no_open_redirect",
    value=None,
    expected="Untrusted redirect targets cannot send users off-site.",
)
