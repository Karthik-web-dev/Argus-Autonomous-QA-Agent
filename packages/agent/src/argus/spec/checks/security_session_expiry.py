from .common import define_check

# Signs in through the page's own form with throwaway data, signs out, then reuses the old
# session cookie: a server that never ended the session still shows signed-in content.
CHECK = define_check(
    id="security-session-expiry",
    title="Expired session",
    category="security",
    family="password",
    action="fill",
    value="Argus-Test-Passw0rd!",
    expected="Expired sessions are redirected safely and private data is cleared.",
    flow="session_expiry",
)
