"""Test-only helper that caps idle queue.get(timeout=1) waits in wecom_notifier.

Patches only the module-level ``queue`` attribute on wecom_notifier's two
manager modules -- never the global stdlib ``queue`` module -- so worker
threads exit promptly on fixture teardown without altering production code.
"""

import queue
from types import SimpleNamespace

from wecom_notifier.platforms.feishu import notifier as feishu_notifier_module
from wecom_notifier.platforms.wecom import manager as wecom_manager_module

_FAST_POLL_TIMEOUT_SECONDS = 0.02


class FastQueue(queue.Queue):
    """queue.Queue subclass that caps blocking get() timeouts."""

    def get(self, block: bool = True, timeout: float | None = None):
        if block and timeout is not None and timeout > _FAST_POLL_TIMEOUT_SECONDS:
            timeout = _FAST_POLL_TIMEOUT_SECONDS
        return super().get(block=block, timeout=timeout)


def patch_notifier_queues(monkeypatch) -> None:
    """Locally patch wecom_notifier manager modules to instantiate FastQueue."""
    namespace = SimpleNamespace(Queue=FastQueue, Empty=queue.Empty)
    monkeypatch.setattr(wecom_manager_module, "queue", namespace)
    monkeypatch.setattr(feishu_notifier_module, "queue", namespace)


def assert_fast_queues(wecom_notifier, feishu_notifier) -> None:
    """Tripwire: fail fast if wecom_notifier stops using the patched queue."""
    managers = (
        *list(wecom_notifier.webhook_managers.values()),
        *list(feishu_notifier._managers.values()),
    )
    for manager in managers:
        assert type(manager.message_queue) is FastQueue, (
            f"Expected FastQueue for {manager.webhook_url}, "
            f"got {type(manager.message_queue)!r}"
        )
