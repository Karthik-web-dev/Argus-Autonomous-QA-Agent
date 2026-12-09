from .common import define_check

CHECK = define_check(
    id="form-sql-payload",
    title="SQL-shaped input",
    category="forms",
    family="form",
    action="fill",
    value="' OR '1'='1",
    expected="SQL-shaped input is treated as ordinary user data or rejected; it never causes a server error.",
    flow="payload",
)

