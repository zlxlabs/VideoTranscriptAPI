"""Schema 定义模块

每份 schema 只有一处定义：
- KEY_INFO_SCHEMA / SPEAKER_MAPPING_SCHEMA / SHARE_CARD_SCHEMA 等「喂给模型的
  结构化输出契约」定义在 ``llm/prompts/schemas`` 下（与提示词同目录）。
- 统一质量验证定义在 ``llm/schemas/unified_validation.py``；
  校对结果定义在 ``llm/schemas/calibration.py``。

历史遗留的两份通用校对验证 schema（``VALIDATION_RESULT_SCHEMA``，本包与
``llm/prompts/schemas`` 各一份）以及 ``llm/prompts/schemas`` 下的统一验证
候选副本没有任何生产消费者，已随结构化输出卡删除，不再保留第二份定义。
"""

from .calibration import CALIBRATION_RESULT_SCHEMA
from .unified_validation import UNIFIED_VALIDATION_SCHEMA
from .speaker_mapping import SPEAKER_MAPPING_SCHEMA

__all__ = [
    "CALIBRATION_RESULT_SCHEMA",
    "UNIFIED_VALIDATION_SCHEMA",
    "SPEAKER_MAPPING_SCHEMA",
]
