"""Browser perception adapters."""

from argus.perception.hover_probe import (
    ORACLE_HOVER_ONLY,
    ORACLE_OPACITY_FOCUSABLE,
    ORACLE_STUCK_MENU,
    FocusStop,
    HidingMechanism,
    HoverProbeResult,
    HoverProbeTargetResult,
    RevealedElement,
    hover_symptom_matcher,
    probe_page_hover,
    run_hover_probe,
    run_hover_probe_sync,
)

__all__ = [
    "ORACLE_HOVER_ONLY",
    "ORACLE_OPACITY_FOCUSABLE",
    "ORACLE_STUCK_MENU",
    "FocusStop",
    "HidingMechanism",
    "HoverProbeResult",
    "HoverProbeTargetResult",
    "RevealedElement",
    "hover_symptom_matcher",
    "probe_page_hover",
    "run_hover_probe",
    "run_hover_probe_sync",
]
