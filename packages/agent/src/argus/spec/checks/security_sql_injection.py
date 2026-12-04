from .common import define_check

# Submits the form so the server really receives the string. A server error on
# that request is reported by the HTTP oracle; a clean rejection is fine.
CHECK = define_check(
    id="security-sql-injection",
    title="SQL-shaped input reaching the server",
    category="security",
    family="text_input",
    action="fill",
    value="' OR '1'='1' --",
    expected="SQL-shaped input is rejected or stored as plain text; it never causes a server error.",
    flow="submit_payload",
)
