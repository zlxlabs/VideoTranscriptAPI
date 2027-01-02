"""Speaker mapping JSON schema -- backward-compatible re-export.

Canonical definition lives in ``llm/schemas/speaker_mapping.py`` (matching
``validation.py`` and ``unified_validation.py`` in this package).
"""

from ...schemas.speaker_mapping import (
    SPEAKER_EVIDENCE_TYPES,
    SPEAKER_MAPPING_SCHEMA,
    SPEAKER_MAPPING_SCHEMA_VERSION,
    SPEAKER_ROLE_TYPES,
)

__all__ = [
    "SPEAKER_MAPPING_SCHEMA_VERSION",
    "SPEAKER_ROLE_TYPES",
    "SPEAKER_EVIDENCE_TYPES",
    "SPEAKER_MAPPING_SCHEMA",
]
