"""Build the short, copyable receipt appended after a full completion summary."""

from .channel import _apply_risk_control_safe, build_task_notification_heading
from ..rendering.share_overview import resolve_share_overview


def build_completion_share_receipt(task: dict, view_url: str) -> str:
    """Build a compact receipt from the persisted task snapshot and view URL."""
    task = task or {}
    lines = [
        build_task_notification_heading(
            task.get("task_id"), task.get("title"), task.get("url") or "", icon="✅",
        )
    ]
    original_url = task.get("url")
    source_label = task.get("source_label")
    if source_label:
        lines.append(f"来源：{source_label}")
    if original_url and not source_label:
        lines.append(f"原始地址：{original_url}")
    elif original_url and source_label and original_url != source_label:
        lines.append(f"原始地址：{original_url}")
    if view_url:
        lines.extend(["", f"总结和校对：{view_url}"])

    snapshot = task.get("terminal_snapshot") or {}
    result = snapshot.get("result") if isinstance(snapshot, dict) else None
    notice = None
    paragraph = ""
    if not isinstance(result, dict) or not result:
        notice = "⚠️ 总结未能载入，请在网页查看"
    elif snapshot.get("calibrate_only"):
        notice = "ℹ️ 仅完成校对，未生成总结"
    elif result.get("skip_summary"):
        notice = "ℹ️ 总结未生成"
    else:
        stats = result.get("stats", {})
        summary_status = stats.get("summary_status")
        if summary_status == "failed":
            notice = "⚠️ 总结生成失败"
        elif summary_status == "disabled":
            notice = "ℹ️ 总结未启用"
        else:
            summary = result.get("内容总结")
            if not isinstance(summary, str) or not summary.strip():
                notice = "ℹ️ 总结未生成"
            else:
                share_card = result.get("share_card")
                if not isinstance(share_card, dict) and isinstance(snapshot, dict):
                    share_card = snapshot.get("share_card")
                paragraph = resolve_share_overview(summary, share_card)
                if paragraph:
                    paragraph = _apply_risk_control_safe(
                        paragraph, text_type="summary",
                    )

    if paragraph:
        lines.extend(["", paragraph])
    elif notice:
        lines.extend(["", notice])
    return "\n".join(lines)
