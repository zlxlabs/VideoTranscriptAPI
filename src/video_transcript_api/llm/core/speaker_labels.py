"""Shared speaker label constants and pure helpers for llm.core.

Kept free of imports from ``speaker_inferencer``, ``speaker_duo_inference``,
``speaker_confidence_level``, and ``speaker_naming_rules`` so those modules
form a strict DAG.
"""

import re
from typing import Any, Dict, List, Optional

# Maximum number of trailing segments inspected after a call quote.
CALL_RESPONSE_WINDOW = 3

# Generic honorifics rejected as standalone speaker names (strip().casefold()).
GENERIC_HONORIFIC_NAMES = frozenset({
    "老板", "老师", "同学", "朋友", "主持", "主持人", "嘉宾",
    "主播", "大家", "观众", "host", "guest", "speaker",
})

# Evidence tier markers shared across naming rules and confidence scoring.
DUO_EVIDENCE_TIER = "duo_metadata_role"
SOLO_HOST_EVIDENCE_TIER = "solo_host_metadata"
DUO_ROSTER_EVIDENCE_TIER = "duo_roster_exclusion"


def is_generic_honorific_name(name: Any) -> bool:
    """Return True when ``name`` is a bare generic honorific string."""
    if not isinstance(name, str):
        return False
    return name.strip().casefold() in GENERIC_HONORIFIC_NAMES


def resolve_dialog_speaker(dialog: Dict) -> Optional[object]:
    """Resolve a dialog entry's speaker label via speaker/spk/speaker_id."""
    for field in ("speaker", "spk", "speaker_id"):
        if field in dialog and dialog[field] is not None:
            return dialog[field]
    return None


def build_fallback_label(speaker: str, speakers: List[str]) -> str:
    """Build localized fallback placeholder label (e.g. Speaker 1 / 说话人1)."""
    match = re.search(r"(\d+)", speaker)
    if match:
        n = match.group(1)
    else:
        n = str(speakers.index(speaker) + 1)
    from ...i18n import get_language

    if get_language() == "en":
        return f"Speaker {n}"
    return f"说话人{n}"
