from .common import define_check

CHECK = define_check(
    id="form-rtl-text",
    title="Right-to-left text",
    category="forms",
    family="form",
    action="fill",
    # "Qa7" is a plain-ASCII marker: if it comes back without the rest, the text was lost.
    value="Qa7 مرحبا بالعالم",
    expected="Right-to-left text is saved and shown back intact: not reversed, clipped or stripped.",
    flow="saved_text",
)
