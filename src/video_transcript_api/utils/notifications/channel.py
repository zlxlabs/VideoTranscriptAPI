"""
Multi-channel notification abstraction.

Defines NotificationChannel protocol and concrete implementations
for WeChat Work (WeComChannel) and Feishu/Lark (FeishuChannel).
"""

from typing import Optional, Protocol, runtime_checkable

from wecom_notifier import FeishuNotifier

from ..logging import setup_logger, load_config
from .formatting import (
    _apply_risk_control_safe,
    _clean_url,
    _default_task_title,
    _get_risk_control,
    _get_status_emoji,
    build_task_notification_heading,
    build_task_status_content,
)
from .url_protection import _protect_urls, _restore_urls
from .wechat import WechatNotifier

logger = setup_logger("notification_channel")


def _webhook_allowed_at_send(webhook: str) -> bool:
    """Re-check an official notification host immediately before sending.

    A refused destination is not posted. The warning line carries the
    outbound-request-rejected code so the refusal stays grep-able.
    """
    from ..outbound_request_policy import (
        OutboundRequestRejected,
        assert_official_webhook,
    )

    try:
        assert_official_webhook(webhook)
    except OutboundRequestRejected:
        logger.warning("outbound-request-rejected webhook send skipped")
        return False
    return True

# Global FeishuNotifier singleton
_global_feishu_notifier: Optional[FeishuNotifier] = None


def init_global_feishu_notifier():
    """Initialize global FeishuNotifier singleton."""
    global _global_feishu_notifier
    if _global_feishu_notifier is None:
        config = load_config()
        secret = config.get("feishu", {}).get("secret")
        _global_feishu_notifier = FeishuNotifier(secret=secret)
        from ..outbound_request_policy import configure_webhook_sender
        configure_webhook_sender(_global_feishu_notifier)
        logger.info("Global FeishuNotifier initialized")


def shutdown_global_feishu_notifier():
    """Shutdown global FeishuNotifier singleton."""
    global _global_feishu_notifier
    if _global_feishu_notifier is not None:
        _global_feishu_notifier.stop_all()
        _global_feishu_notifier = None
        logger.info("Global FeishuNotifier shut down")


def _get_global_feishu_notifier() -> FeishuNotifier:
    """Get or lazily initialize the global FeishuNotifier."""
    global _global_feishu_notifier
    if _global_feishu_notifier is None:
        logger.warning("Global FeishuNotifier not initialized, auto-initializing")
        init_global_feishu_notifier()
    return _global_feishu_notifier


@runtime_checkable
class NotificationChannel(Protocol):
    """Protocol for notification channels."""

    @property
    def name(self) -> str: ...

    @property
    def is_enabled(self) -> bool: ...

    def send_text(self, content: str, webhook: str = None) -> bool: ...

    def send_rich(self, content: str, webhook: str = None, **kwargs) -> bool: ...

    def notify_task_status(self, url: str, status: str, **kwargs) -> bool: ...


class FeishuChannel:
    """Feishu notification channel using FeishuNotifier from wecom-notifier."""

    def __init__(self, webhook: str = None, secret: str = None):
        config = load_config()
        feishu_config = config.get("feishu", {})
        self.webhook = webhook or feishu_config.get("webhook")
        self.notifier = _get_global_feishu_notifier()

        if not self.webhook:
            logger.debug("Feishu webhook not configured, channel disabled")
        else:
            logger.debug("FeishuChannel initialized")

    @property
    def name(self) -> str:
        return "feishu"

    @property
    def is_enabled(self) -> bool:
        return bool(self.webhook)

    def send_text(self, content: str, webhook: str = None) -> bool:
        """Send plain text via Feishu webhook bot.

        ``webhook`` is the ONLY target: tenant sends must pass the task's
        declared address, and no channel-level global fallback exists (C1
        stop-leak). ``None`` means the caller has no declared target.
        """
        target = webhook
        if not target:
            logger.warning("[feishu] No declared webhook for send_text, skipping")
            return False
        if not content or not content.strip():
            logger.warning("[feishu] Empty content, skipping send_text")
            return False
        if not _webhook_allowed_at_send(target):
            return False
        try:
            self.notifier.send_text(
                webhook_url=target, content=content, async_send=True,
            )
            logger.debug(f"[feishu] Text submitted: {content[:50]}...")
            return True
        except Exception as e:
            logger.exception(f"[feishu] send_text failed: {e}")
            return False

    def send_rich(self, content: str, webhook: str = None, title: str = "通知", **kwargs) -> bool:
        """Send rich content as Feishu card (accepts markdown).

        ``webhook`` is the ONLY target; no channel-level global fallback (C1
        stop-leak)."""
        target = webhook
        if not target:
            logger.warning("[feishu] No declared webhook for send_rich, skipping")
            return False
        if not content or not content.strip():
            logger.warning("[feishu] Empty content, skipping send_rich")
            return False
        if not _webhook_allowed_at_send(target):
            return False
        try:
            self.notifier.send_card(
                webhook_url=target, content=content, title=title, async_send=True,
            )
            logger.debug(f"[feishu] Card submitted: {content[:50]}...")
            return True
        except Exception as e:
            logger.exception(f"[feishu] send_rich failed: {e}")
            return False

    def notify_task_status(
        self,
        url: str,
        status: str,
        error: str = None,
        title: str = None,
        author: str = None,
        transcript: str = None,
        webhook: str = None,
        view_url: str = None,
        task_id: str = None,
        completion_body: str = None,
        completion_receipt: str = None,
    ) -> bool:
        """Submit full status content before an optional completion receipt."""
        content = build_task_status_content(
            url, status, error, title, author, transcript,
            view_url=view_url, task_id=task_id, completion_body=completion_body,
        )
        heading = content.splitlines()[0]
        accepted = self.send_rich(content, webhook=webhook, title=heading)
        if not accepted or completion_receipt is None:
            return accepted
        receipt_heading = completion_receipt.splitlines()[0]
        return self.send_rich(
            completion_receipt, webhook=webhook, title=receipt_heading,
        )


class WeComChannel:
    """WeChat Work notification channel — wraps existing WechatNotifier."""

    def __init__(self, webhook: str = None):
        self._notifier = WechatNotifier(webhook)

    @property
    def name(self) -> str:
        return "wechat"

    @property
    def webhook(self) -> Optional[str]:
        """Global group webhook (ops-alert target only, never a tenant fallback)."""
        return self._notifier.webhook

    @property
    def is_enabled(self) -> bool:
        return bool(self._notifier.webhook)

    def _notifier_for(self, webhook: str) -> "WechatNotifier":
        """Notifier bound to the declared tenant webhook (shared instance when
        it equals the global one, a fresh wrapper otherwise)."""
        if webhook and webhook != self._notifier.webhook:
            return WechatNotifier(webhook)
        return self._notifier

    def send_text(self, content: str, webhook: str = None, **kwargs) -> bool:
        """Send text via WeCom to the declared webhook; no global fallback (C1)."""
        if not webhook:
            logger.warning("[wechat] No declared webhook for send_text, skipping")
            return False
        return self._notifier_for(webhook).send_text(content)

    def send_rich(self, content: str, webhook: str = None, **kwargs) -> bool:
        """Send rich content via WeCom markdown to the declared webhook; no
        global fallback (C1)."""
        if not webhook:
            logger.warning("[wechat] No declared webhook for send_rich, skipping")
            return False
        return self._notifier_for(webhook).send_markdown_v2(
            content, skip_risk_control=True,
        )

    def notify_task_status(
        self,
        url: str,
        status: str,
        error: str = None,
        title: str = None,
        author: str = None,
        transcript: str = None,
        webhook: str = None,
        view_url: str = None,
        task_id: str = None,
        completion_body: str = None,
        completion_receipt: str = None,
    ) -> bool:
        """Submit full status content before an optional WeCom receipt."""
        if not webhook:
            logger.warning("[wechat] No declared webhook for notify_task_status, skipping")
            return False
        return self._notifier_for(webhook).notify_task_status(
            url, status, error, title, author, transcript,
            view_url=view_url, task_id=task_id, completion_body=completion_body,
            completion_receipt=completion_receipt,
        )
