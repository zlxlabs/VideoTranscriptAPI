"""验证结果 JSON Schema —— 兼容导入路径的 re-export

规范定义唯一在 ``llm/schemas/validation.py``。本模块只做 re-export，不重复
定义，避免两份 schema 漂移不同步；保留这条旧导入路径是为了不破坏可能存在的
既有调用方（与本包 speaker_mapping 的处理方式一致）。
"""

from ...schemas.validation import VALIDATION_RESULT_SCHEMA

__all__ = ["VALIDATION_RESULT_SCHEMA"]
