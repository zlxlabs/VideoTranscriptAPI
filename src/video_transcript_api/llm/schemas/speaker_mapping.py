"""Speaker mapping JSON schema (canonical definition).

schema_version=2 (evidence adjudication): LLM returns candidate lists with
``evidence_type`` and ``evidence_quote``. The program verifies every quote
verbatim against the prompt input before adopting a speaker name.
"""

from ...utils.llm_status import SPEAKER_MAPPING_SCHEMA_VERSION

# Role domain values; anything outside (including unknown) closes duo paths.
SPEAKER_ROLE_TYPES = (
    "host",
    "guest",
    "unknown",
)

# Evidence type domain values; anything outside is rejected fail-closed.
SPEAKER_EVIDENCE_TYPES = (
    "dialog_address",
    "title_credit",
    "author_host",
    "description_roster",
)

SPEAKER_MAPPING_SCHEMA = {
    "type": "object",
    "properties": {
        "speaker_mapping": {
            "type": "object",
            "description": "说话人标识到真实姓名的映射",
            "additionalProperties": {
                "type": "string"
            }
        },
        "confidence": {
            "type": "object",
            "description": "每个映射的置信度 (0-1)；仅作诊断记录，不参与采用判定",
            "additionalProperties": {
                "type": "number"
            }
        },
        "candidates": {
            "type": "object",
            "description": (
                "每个说话人的候选名列表；evidence_quote 必须逐字摘抄自输入文本，"
                "程序将逐字核对，核对失败的候选作废；evidence_type 为 "
                "dialog_address 时，evidence_quote 必须包含该候选名本身"
                "（如称呼句「大家好，我是柠姐」支持名字「柠姐」），"
                "未提及名字的发言段落不构成该名字的证据"
            ),
            "additionalProperties": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "候选显示名",
                        },
                        "evidence_type": {
                            "type": "string",
                            "enum": list(SPEAKER_EVIDENCE_TYPES),
                            "description": "证据类型",
                        },
                        "evidence_quote": {
                            "type": "string",
                            "description": "逐字摘自输入文本的原文引用",
                        },
                    },
                    "required": ["name", "evidence_type", "evidence_quote"],
                    "additionalProperties": False,
                },
            },
        },
        "roles": {
            "type": "object",
            "description": (
                "每个说话人的角色判断：host=主持人（提问与引导方），"
                "guest=被访谈嘉宾，unknown=分不清时的诚实答案；"
                "判断依据只有对话内容，发布账号（作者）不一定是主持人"
            ),
            "additionalProperties": {
                "type": "string",
                "enum": list(SPEAKER_ROLE_TYPES),
            },
        },
        "reasoning": {
            "type": "string",
            "description": "推断依据说明"
        }
    },
    "required": ["speaker_mapping", "confidence", "candidates", "roles", "reasoning"],
    "additionalProperties": False
}

__all__ = [
    "SPEAKER_MAPPING_SCHEMA_VERSION",
    "SPEAKER_ROLE_TYPES",
    "SPEAKER_EVIDENCE_TYPES",
    "SPEAKER_MAPPING_SCHEMA",
]
