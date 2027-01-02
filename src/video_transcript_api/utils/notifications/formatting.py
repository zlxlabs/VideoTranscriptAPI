"""Shared URL cleaning and task-status content builders for notification channels.

Kept below both ``channel.py`` and ``wechat.py`` so concrete notifiers do not
import back into ``channel.py``.
"""

import re

from .url_protection import _protect_urls, _restore_urls


def _clean_url(url: str) -> str:
    """Clean tracking parameters from URL (shared across channels)."""
    if re.match(r"https?://(?:[\w-]+\.)*(?:bilibili\.com|b23\.tv)(?::\d+)?(?:[/?#]|$)", url, re.I):
        base, separator, query = url.split("#", 1)[0].partition("?")
        if not separator:
            return url
        kept = [p for p in query.split("&") if p.startswith("p=")]
        return f"{base}?{'&'.join(kept)}" if kept else base
    if "xiaohongshu.com" in url or "xhslink.com" in url or "xhslink.cn" in url:
        if "?" in url:
            base, query = url.split("?", 1)
            kept = [p for p in query.split("&") if p.startswith("xsec_token=")]
            return f"{base}?{'&'.join(kept)}" if kept else base
        return url
    elif "youtube.com" in url or "youtu.be" in url:
        if "?" in url:
            base, query = url.split("?", 1)
            kept = [p for p in query.split("&") if p.startswith("v=")]
            return f"{base}?{'&'.join(kept)}" if kept else base
        return url
    else:
        return url.split("?")[0] if "?" in url else url


def _get_status_emoji(status: str, error: str = None) -> str:
    """Get emoji for task status (shared across channels)."""
    if error or "失败" in status or "异常" in status or "错误" in status:
        return "❌"
    if "开始" in status or "处理" in status:
        return "🔄"
    if "下载" in status:
        if "正在下载" in status:
            return "⬇️"
        if "下载完成" in status or "下载成功" in status:
            return "✅"
        return "📥"
    if "转录" in status:
        if "正在转录" in status:
            return "🎤"
        if "转录完成" in status or "转录成功" in status:
            return "✅"
        return "📝"
    if "完成" in status or "成功" in status:
        return "✅"
    if "等待" in status or "队列" in status:
        return "⏳"
    if "缓存" in status:
        return "💾"
    if "平台字幕" in status:
        return "📄"
    return "🔄"


def _get_risk_control():
    """Get risk control module (shared across channels)."""
    try:
        from video_transcript_api.risk_control import is_enabled, sanitize_text

        class RiskControlWrapper:
            @staticmethod
            def is_enabled():
                return is_enabled()

            @staticmethod
            def sanitize_text(text, text_type="general"):
                return sanitize_text(text, text_type)

        return RiskControlWrapper()
    except ImportError:
        return None


def _apply_risk_control_safe(content: str, text_type: str = "general") -> str:
    """Apply risk control with URL protection (shared across channels)."""
    if not content or not content.strip():
        return content
    protected_content, url_map = _protect_urls(content)
    rc = _get_risk_control()
    if rc and rc.is_enabled():
        try:
            result = rc.sanitize_text(protected_content, text_type=text_type)
            sanitized = result["sanitized_text"]
        except Exception:
            sanitized = protected_content
    else:
        sanitized = protected_content
    return _restore_urls(sanitized, url_map)


def _default_task_title(url: str) -> str:
    """Return the established platform title, or the cleaned URL."""
    for domain, title in (
        (("youtube.com", "youtu.be"), "YouTube视频转录"),
        (("bilibili.com", "b23.tv"), "Bilibili视频转录"),
        (("xiaoyuzhoufm.com",), "小宇宙播客转录"),
        (("podcasts.apple.com",), "Apple播客转录"),
        (("xiaohongshu.com", "xhslink.com", "xhslink.cn"), "小红书内容转录"),
        (("douyin.com",), "抖音视频转录"),
        (("weixin.qq.com",), "视频号视频转录"),
        (("twitter.com", "x.com"), "X视频转录"),
    ):
        if any(host in (url or "") for host in domain):
            return title
    return _clean_url(url or "")


def build_task_notification_heading(
    task_id: str, title: str = None, url: str = "", icon: str = "📥",
) -> str:
    """Build the shared task-notification heading for both channels."""
    short_id = (task_id or "000000").removeprefix("task_")[:6]
    display_title = title or _default_task_title(url)
    display_title = _apply_risk_control_safe(display_title, text_type="title")
    return f"{icon} [#{short_id}] {display_title}"


def build_task_status_content(
    url: str,
    status: str,
    error: str = None,
    title: str = None,
    author: str = None,
    transcript: str = None,
    view_url: str = None,
    task_id: str = None,
    completion_body: str = None,
) -> str:
    """Build task status notification content (shared across channels)."""
    clean = _clean_url(url)
    emoji = _get_status_emoji(status, error)
    if "已接收" in status:
        emoji = "📥"

    heading = build_task_notification_heading(task_id, title, url, emoji)
    if author:
        author = _apply_risk_control_safe(author, text_type="author")

    content = f"{heading}\n\n{clean}\n\n**状态：** {status}"
    if author:
        content += f"\n\n**作者：** {author}"
    if error:
        content += f"\n\n**错误：** {error}"
    if transcript and "转录完成" in status:
        preview = transcript[:100] + ("..." if len(transcript) > 100 else "")
        content += f"\n\n**转录预览：**\n```\n{preview}\n```"
    if view_url and not completion_body:
        content += f"\n\n🔗 查看：{view_url}"
    # This layer does not truncate completion_body; chunking is handled by
    # wecom-notifier. Feishu interactive cards are not chunked yet, and WeCom
    # has boundary issues with overly long single lines.
    if completion_body:
        safe_body = _apply_risk_control_safe(completion_body, text_type="summary")
        content += f"\n\n{safe_body}"
    return content
