"""统一质量验证结果 JSON Schema —— 兼容导入路径的 re-export

规范定义唯一在 ``llm/schemas/unified_validation.py``（真实消费者
``validators/unified_quality_validator.py`` 从这里导入）。本模块只做
re-export，不再保留第二份定义，避免两份 schema 漂移不同步。
"""

from ...schemas.unified_validation import UNIFIED_VALIDATION_SCHEMA

__all__ = ["UNIFIED_VALIDATION_SCHEMA"]
