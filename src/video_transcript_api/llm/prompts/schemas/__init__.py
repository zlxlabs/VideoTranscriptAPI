"""Schema 定义模块

模型结构化输出契约的唯一定义处（与提示词同目录）。
统一质量验证的契约定义在 ``llm/schemas/unified_validation.py``，
校对结果契约在 ``llm/schemas/calibration.py``——本包不再保留它们的副本。
"""

from .key_info import KEY_INFO_SCHEMA
from .share_card import SHARE_CARD_SCHEMA
from .speaker_mapping import SPEAKER_MAPPING_SCHEMA

__all__ = [
    "KEY_INFO_SCHEMA",
    "SHARE_CARD_SCHEMA",
    "SPEAKER_MAPPING_SCHEMA",
]
