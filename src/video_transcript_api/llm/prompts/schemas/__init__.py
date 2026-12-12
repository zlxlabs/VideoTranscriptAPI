"""Schema 定义模块

模型结构化输出契约的唯一定义处（与提示词同目录）：KEY_INFO / SPEAKER_MAPPING /
SHARE_CARD。统一质量验证与校对结果的契约定义在 ``llm/schemas`` 下，本包里的
``unified_validation`` / ``validation`` 只是对它们的 re-export（保留旧导入路径
兼容，不是第二份定义），因此不会出现两份 schema 漂移。
"""

from .key_info import KEY_INFO_SCHEMA
from .share_card import SHARE_CARD_SCHEMA
from .speaker_mapping import SPEAKER_MAPPING_SCHEMA
from .unified_validation import UNIFIED_VALIDATION_SCHEMA
from .validation import VALIDATION_RESULT_SCHEMA

__all__ = [
    "KEY_INFO_SCHEMA",
    "SHARE_CARD_SCHEMA",
    "SPEAKER_MAPPING_SCHEMA",
    "UNIFIED_VALIDATION_SCHEMA",
    "VALIDATION_RESULT_SCHEMA",
]
