"""Outbox acceptance semantics: which router results mark a row sent.

Split out of test_terminal_notification_outbox.py (file-size ratchet).
Invariant 4 lives here: one rejected declared channel keeps the whole
notice unaccepted; only all-declared-accepted marks the row sent, and a
mixed result stays pending for the next retry round.
"""

from unittest.mock import MagicMock

import pytest

from src.video_transcript_api.api.services.terminal_status import (
    _notification_accepted,
    deliver_pending_terminal_notifications,
    finalize_terminal_status_and_notify,
)
from src.video_transcript_api.cache.cache_manager import CacheManager
from src.video_transcript_api.utils.task_status import TaskStatus

from tests.unit.test_terminal_notification_outbox import _outbox_state


@pytest.fixture
def cm(tmp_path):
    manager = CacheManager(cache_dir=str(tmp_path / "cache"))
    yield manager
    manager.close()


class TestNotificationAcceptance:
    @pytest.mark.parametrize(
        ("result", "declared", "accepted"),
        [
            (None, {"wechat": "h"}, False),
            ({"wechat": False}, {"wechat": "h"}, False),
            ({"wechat": True}, {"wechat": "h"}, True),
            # One rejected declared channel keeps the whole notice unaccepted.
            ({"wechat": False, "feishu": True}, {"wechat": "h", "feishu": "h"}, False),
            # Declared but missing from the result is not success.
            ({"feishu": True}, {"wechat": "h", "feishu": "h"}, False),
            ({"wechat": object()}, {"wechat": "h"}, False),
            ({"wechat": "ok"}, {"wechat": "h"}, False),
            ({"wechat": 1}, {"wechat": "h"}, False),
            ({"wechat": []}, {"wechat": "h"}, False),
            ({"wechat": {}}, {"wechat": "h"}, False),
            ({}, {"wechat": "h"}, False),
            ({}, {}, True),
            ("True", {"wechat": "h"}, False),
            ({"wechat": False, "feishu": False}, {"wechat": "h", "feishu": "h"}, False),
        ],
    )
    def test_only_dict_with_accepted_channel_is_accepted(self, result, declared, accepted):
        assert _notification_accepted(result, declared_targets=declared) is accepted

    def test_mixed_channel_acceptance_keeps_row_pending_for_retry(self, cm):
        """feishu accepted + wechat rejected => row stays pending; replay
        re-sends only the remaining wechat target."""
        task_id = cm.create_task(
            url="https://example.com/v1",
            notify_targets={"wechat": "hook-w", "feishu": "hook-f"},
        )["task_id"]
        cm.update_task_status(task_id, TaskStatus.PROCESSING)
        router = MagicMock()
        router.notify_task_status.return_value = {"wechat": False, "feishu": True}

        assert finalize_terminal_status_and_notify(
            task_id,
            TaskStatus.FAILED,
            error_message="boom",
            cache_manager=cm,
            router=router,
        ) is True
        assert _outbox_state(cm, task_id)["notified_at"] is None
        assert cm.is_terminal_notification_pending(task_id) is True
        first_webhooks = router.notify_task_status.call_args.kwargs["webhooks"]
        assert set(first_webhooks) == {"wechat", "feishu"}

        router.notify_task_status.reset_mock()
        router.notify_task_status.return_value = {"wechat": True}
        assert deliver_pending_terminal_notifications(cm, router=router) == 1
        assert _outbox_state(cm, task_id)["notified_at"] is not None
        replay_webhooks = router.notify_task_status.call_args.kwargs["webhooks"]
        assert replay_webhooks == {"wechat": "hook-w"}
