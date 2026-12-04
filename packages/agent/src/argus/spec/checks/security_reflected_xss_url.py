from .common import define_check

CHECK = define_check(
    id="security-reflected-xss-url",
    title="Reflected XSS in query parameters",
    category="security",
    family="any",
    action="goto",
    value="<img src=x onerror=alert(1)>",
    expected="Query-string values are escaped when shown and cannot execute as markup.",
    flow="query_payload",
)
