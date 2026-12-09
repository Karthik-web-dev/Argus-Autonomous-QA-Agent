from .common import define_check

# Clicks a control that saves state (favorite, bookmark, follow, ...), then replays the
# request it sent with a foreign Origin, the way a forged cross-site request would arrive.
CHECK = define_check(
    id="security-csrf-state-change",
    title="Cross-site state change",
    category="security",
    family="list",
    action="click",
    value=None,
    expected="State-changing actions reject requests without valid same-site protections.",
    flow="csrf",
)
