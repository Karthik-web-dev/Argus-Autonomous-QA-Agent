from .common import define_check

CHECK = define_check(
    id="security-stored-xss",
    title="Stored XSS input",
    category="security",
    family="text_input",
    action="fill",
    value="<img src=x onerror=alert(1)>",
    expected="Markup saved through a form is rejected or shown back as plain text after a reload; "
             "it never executes.",
    flow="stored_payload",
)
