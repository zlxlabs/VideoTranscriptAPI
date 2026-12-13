"""统一质量验证结果 JSON Schema

唯一一份定义（统一验证的真实消费者 `validators/unified_quality_validator.py`
从这里导入）。严格模式（strict）要求根对象关闭且 required 列全所有属性，
因此 issues / deleted_content_analysis / recommendation 也必须出现在 required
里——模型省略它们时会在 json_object 模式下被判缺字段并进入自校正，而不是
靠消费侧的 `.get(..., 默认值)` 兜住。
"""

UNIFIED_VALIDATION_SCHEMA = {
    "type": "object",
    "properties": {
        "scores": {
            "type": "object",
            "properties": {
                "accuracy": {"type": "number", "minimum": 0, "maximum": 10},
                "completeness": {"type": "number", "minimum": 0, "maximum": 10},
                "fluency": {"type": "number", "minimum": 0, "maximum": 10},
                "format": {"type": "number", "minimum": 0, "maximum": 10},
            },
            "required": ["accuracy", "completeness", "fluency", "format"],
            "additionalProperties": False,
        },
        "issues": {
            "type": "array",
            "items": {"type": "string"},
        },
        "deleted_content_analysis": {"type": "string"},
        "recommendation": {"type": "string"},
    },
    "required": [
        "scores",
        "issues",
        "deleted_content_analysis",
        "recommendation",
    ],
    "additionalProperties": False,
}
