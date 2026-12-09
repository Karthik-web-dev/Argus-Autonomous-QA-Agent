from .common import define_check

CHECK = define_check(
    id="form-unicode",
    title="Unicode input",
    category="forms",
    family="form",
    action="fill",
    # "Qa7" is a plain-ASCII marker: if it comes back without the rest, the text was mangled.
    value="Qa7 Zoë 李 😊",
    expected="Text with accents, CJK and emoji is saved and shown back exactly, without encoding loss.",
    flow="saved_text",
)

