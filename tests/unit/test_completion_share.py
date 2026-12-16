"""Share receipt contracts use the structured overview, never the first paragraph."""

import pytest

from src.video_transcript_api.utils.notifications.completion_share import (
    build_completion_share_receipt,
)
from src.video_transcript_api.utils.rendering.share_overview import (
    extract_overview_paragraph,
    resolve_share_overview,
)


CARD_OVERVIEW = "卡片结构化概述：核心论题与结论一句话说清。"
HEADING_SUMMARY = (
    "# 摘要标题\n\n"
    "**这是副标题，不是概述。**\n\n"
    "## 📌 概述（Overview）\n\n"
    "标题下的**概述段**落，含[链接](https://example.test/x)。\n\n"
    "第二段不要复制。"
)


def _task(summary, share_card=None, title="分享标题"):
    result = {
        "内容总结": summary,
        "skip_summary": False,
        "stats": {"summary_status": "generated"},
    }
    if share_card is not None:
        result["share_card"] = share_card
    return {
        "task_id": "task_abc123ff",
        "title": title,
        "url": "https://example.test/video?id=original&track=keep",
        "terminal_snapshot": {"result": result, "calibrate_only": False},
    }


@pytest.mark.parametrize(
    ("summary", "expected"),
    [
        (HEADING_SUMMARY, "标题下的概述段落，含链接。"),
        (
            "客套话开场。\n\n### 1. 概述（Overview）\n\n概述正文在这里。\n\n后续段落。",
            "概述正文在这里。",
        ),
        ("前言。\n\n### 1. Overview\n\nEnglish overview paragraph.\n\nMore.", "English overview paragraph."),
        ("#### 概述\n\n四级标题概述段。", "四级标题概述段。"),
        ("# 标题\n\n首段不是概述。\n\n## 主题详述\n\n详述内容。", ""),
        ("这句话提到概述，但不是标题。\n\n普通段落。", ""),
        ("## 讨论概述产生的背景\n\n不应命中段。", ""),
        ("## 概述之外的讨论\n\n不应命中段。", ""),
        ("## 概述（导读）\n\n不应命中段。", ""),
        ("## 🗺️ 概述\n\n地图标题概述段。", "地图标题概述段。"),
        ("## 👩‍💻 概述\n\n连接符标题概述段。", "连接符标题概述段。"),
        ("## 概述：\n\n冒号标题概述段。", "冒号标题概述段。"),
        ("## 概述 📌\n\n尾随标记概述段。", "尾随标记概述段。"),
        ("## 概述\n\n---\n\n分隔线后的概述段。", "分隔线后的概述段。"),
        ("## 概述\n\n- 列表项\n\n列表后的概述段。", "列表后的概述段。"),
        ("````\n```\n## 概述\n\n伪概述。\n```\n````\n\n## 概述\n\n真实概述。", "真实概述。"),
        ("~~~\n## 概述\n\n伪概述。\n~~~\n\n## 概述\n\n真实概述。", "真实概述。"),
        ("## 概述\n\n---\n\n# 下一节\n\n不属于概述。", ""),
        ("## 概述\n\n### 下一节\n\n不属于概述。", ""),
        ("## Overview (概述)\n\nReverse parenthetical overview.\n\nMore.", "Reverse parenthetical overview."),
        ("", ""),
    ],
)
def test_extracts_paragraph_under_overview_heading_only(summary, expected):
    assert extract_overview_paragraph(summary) == expected


def test_card_overview_wins_regardless_of_summary_opening():
    summary = "# 标题\n\n**副标题开头。**\n\n## 概述\n\n标题概述段。"
    assert resolve_share_overview(summary, {"overview": CARD_OVERVIEW}) == CARD_OVERVIEW
    assert resolve_share_overview(summary, {"headline": "h"}) == "标题概述段。"
    assert resolve_share_overview("# 标题\n\n首段。", {"overview": "  "}) == ""
    assert resolve_share_overview("# 标题\n\n首段。", None) == ""


def test_receipt_uses_card_overview():
    receipt = build_completion_share_receipt(
        _task(HEADING_SUMMARY, share_card={"overview": CARD_OVERVIEW}),
        "https://view.test/view/view-token",
    )
    assert receipt == (
        "✅ [#abc123] 分享标题\n"
        "原始地址：https://example.test/video?id=original&track=keep\n\n"
        "总结和校对：https://view.test/view/view-token\n\n"
        + CARD_OVERVIEW
    )
    assert "副标题" not in receipt
    assert "第二段不要复制" not in receipt


def test_receipt_falls_back_to_overview_heading_for_old_card():
    receipt = build_completion_share_receipt(
        _task(HEADING_SUMMARY, share_card={"headline": "旧卡标题", "points": ["要点"]}),
        "https://view.test/view/view-token",
    )
    assert receipt.endswith("标题下的概述段落，含链接。")
    assert "副标题" not in receipt


def test_receipt_without_overview_or_card_omits_summary_paragraph():
    receipt = build_completion_share_receipt(
        _task("# 标题\n\n总结首段不应出现。"),
        "https://view.test/view/view-token",
    )
    assert receipt == (
        "✅ [#abc123] 分享标题\n"
        "原始地址：https://example.test/video?id=original&track=keep\n\n"
        "总结和校对：https://view.test/view/view-token"
    )
    assert "总结首段不应出现" not in receipt


def test_disabled_summary_receipt_keeps_urls_without_summary_paragraph():
    task = {
        "task_id": "task_disabled123",
        "title": "禁用总结标题",
        "url": "https://example.test/video?id=disabled&track=keep",
        "terminal_snapshot": {
            "result": {
                "内容总结": "不得复制的总结正文。",
                "skip_summary": False,
                "stats": {"summary_status": "disabled"},
            },
            "calibrate_only": False,
        },
    }

    receipt = build_completion_share_receipt(
        task, "https://view.test/view/disabled-token"
    )

    assert "不得复制的总结正文。" not in receipt
    assert receipt == (
        "✅ [#disabl] 禁用总结标题\n"
        "原始地址：https://example.test/video?id=disabled&track=keep\n\n"
        "总结和校对：https://view.test/view/disabled-token\n\n"
        "ℹ️ 总结未启用"
    )


@pytest.mark.parametrize(
    ("snapshot", "calibrate_only", "expected_notice"),
    [
        (None, False, "总结未能载入"),
        ({"result": None}, False, "总结未能载入"),
        ({"result": {}}, False, "总结未能载入"),
        (
            {"result": {"内容总结": "", "skip_summary": False, "stats": {"summary_status": "failed"}}},
            False,
            "总结生成失败",
        ),
        (
            {"result": {"内容总结": "不要复制", "skip_summary": True, "stats": {}}},
            False,
            "总结未生成",
        ),
        (
            {"result": {"内容总结": "不要复制", "skip_summary": False, "stats": {}}},
            True,
            "仅完成校对",
        ),
    ],
)
def test_receipt_keeps_view_url_without_fabricating_summary(snapshot, calibrate_only, expected_notice):
    task = {
        "task_id": "task_12345678",
        "title": "状态标题",
        "url": "",
        "terminal_snapshot": {
            **(snapshot or {}),
            "calibrate_only": calibrate_only,
        },
    }

    receipt = build_completion_share_receipt(task, "https://view.test/view/token")

    assert "总结和校对：https://view.test/view/token" in receipt
    assert expected_notice in receipt
    assert "不要复制" not in receipt
    assert "原始地址：" not in receipt
