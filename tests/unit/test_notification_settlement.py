"""D3/#348: settle only when every declared target is explicitly True.

Unassembled declared channels must appear as False (NOTIFY-TARGET-UNASSEMBLED),
must not write notified_at, and replay must not re-push already-True targets.
Zero declared targets still settle once. Cross-process proof is SQLite bytes.
"""

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from loguru import logger as loguru_logger

from src.video_transcript_api.api.services.terminal_status import (
    _notification_accepted,
    deliver_pending_terminal_notifications,
    deliver_terminal_notification,
    finalize_terminal_status_and_notify,
)
from src.video_transcript_api.api.services.view_token_resolver import ViewTokenResolver
from src.video_transcript_api.cache.cache_manager import CacheManager
from src.video_transcript_api.utils.logging.audit_logger import AuditLogger
from src.video_transcript_api.utils.notifications.router import NotificationRouter
from src.video_transcript_api.utils.task_status import TaskStatus


MODULE = "src.video_transcript_api.utils.notifications.router"
WECHAT_HOOK = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=d3-w"
FEISHU_HOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/d3-f"


def _make_channel(name: str, send_ok: bool = True):
    ch = MagicMock()
    ch.name = name
    ch.is_enabled = True
    ch.webhook = f"https://global.example/{name}"
    ch.send_text.return_value = send_ok
    ch.send_rich.return_value = send_ok
    ch.notify_task_status.return_value = send_ok
    return ch


def _router_with(channels):
    router = NotificationRouter.__new__(NotificationRouter)
    router.channels = list(channels)
    return router


@pytest.fixture
def cm(tmp_path):
    manager = CacheManager(cache_dir=str(tmp_path / "cache"))
    yield manager
    manager.close()


def _outbox_notified_at(cm, task_id):
    with sqlite3.connect(cm.db_path) as connection:
        row = connection.execute(
            "SELECT notified_at FROM task_terminal_notifications WHERE task_id = ?",
            (task_id,),
        ).fetchone()
    assert row is not None
    return row[0]


def _outbox_channel_sent(cm, task_id):
    with sqlite3.connect(cm.db_path) as connection:
        payload = connection.execute(
            "SELECT channel_sent FROM task_terminal_notifications WHERE task_id = ?",
            (task_id,),
        ).fetchone()[0]
    return json.loads(payload) if payload else {}


def test_init_failure_emits_unassembled_false_and_error_log():
    records = []
    sink_id = loguru_logger.add(lambda message: records.append(message.record), level="ERROR")
    try:
        with patch(f"{MODULE}.load_config", return_value={}), \
             patch(f"{MODULE}.WeComChannel", side_effect=RuntimeError("boom")), \
             patch(f"{MODULE}.FeishuChannel", return_value=_make_channel("feishu")):
            router = NotificationRouter()
        result = router.notify_task_status(
            url="https://example.test/video",
            status="【任务完成】",
            webhooks={"wechat": WECHAT_HOOK, "feishu": FEISHU_HOOK},
            task_id="task_unassembled001",
        )
    finally:
        loguru_logger.remove(sink_id)

    assert result == {"wechat": False, "feishu": True}
    errors = [
        record["message"] for record in records
        if "NOTIFY-TARGET-UNASSEMBLED" in record["message"]
    ]
    assert len(errors) == 1
    assert "channel=wechat" in errors[0]
    assert "task_id=task_unassembled001" in errors[0]


def test_mixed_unassembled_does_not_write_notified_at_replay_skips_feishu(cm):
    """Declared wechat+feishu, wechat missing: feishu delivered, outbox stays pending.

    After wechat is assembled, replay pushes wechat only and then settles.
    """
    wechat = _make_channel("wechat")
    feishu = _make_channel("feishu")
    router = _router_with([feishu])
    task_id = cm.create_task(
        url="https://example.test/mixed",
        notify_targets={"wechat": WECHAT_HOOK, "feishu": FEISHU_HOOK},
    )["task_id"]
    cm.update_task_status(task_id, TaskStatus.PROCESSING)

    assert finalize_terminal_status_and_notify(
        task_id, TaskStatus.SUCCESS, cache_manager=cm, router=router,
    ) is True
    assert _outbox_notified_at(cm, task_id) is None
    assert cm.is_terminal_notification_pending(task_id) is True
    feishu.notify_task_status.assert_called_once()
    wechat.notify_task_status.assert_not_called()
    assert _outbox_channel_sent(cm, task_id) == {"feishu": True}

    router.channels = [feishu, wechat]
    assert deliver_pending_terminal_notifications(cm, router=router) == 1
    assert _outbox_notified_at(cm, task_id) is not None
    wechat.notify_task_status.assert_called_once()
    feishu.notify_task_status.assert_called_once()
    assert _outbox_channel_sent(cm, task_id) == {"feishu": True, "wechat": True}


def test_single_declared_unassembled_stays_pending_for_replay(cm):
    wechat = _make_channel("wechat")
    router = _router_with([])
    task_id = cm.create_task(
        url="https://example.test/solo",
        notify_targets={"wechat": WECHAT_HOOK},
    )["task_id"]
    cm.update_task_status(task_id, TaskStatus.PROCESSING)

    assert finalize_terminal_status_and_notify(
        task_id, TaskStatus.FAILED, error_message="boom",
        cache_manager=cm, router=router,
    ) is True
    assert _outbox_notified_at(cm, task_id) is None
    assert cm.is_terminal_notification_pending(task_id) is True
    wechat.notify_task_status.assert_not_called()

    router.channels = [wechat]
    assert deliver_pending_terminal_notifications(cm, router=router) == 1
    assert _outbox_notified_at(cm, task_id) is not None
    wechat.notify_task_status.assert_called_once()


def test_retention_discards_pending_notification_and_expires_old_view_token(cm, tmp_path):
    cm.audit_logger = AuditLogger(str(tmp_path / "audit.db"))
    wechat = _make_channel("wechat", send_ok=False)
    router = _router_with([wechat])
    url = "https://example.test/expired-pending"
    task_id = cm.create_task(
        url=url,
        platform="youtube",
        media_id="expired-pending-media",
        notify_targets={"wechat": WECHAT_HOOK},
    )["task_id"]
    old_view_token = cm.get_task_by_id(task_id)["view_token"]
    cm.update_task_status(task_id, TaskStatus.PROCESSING)
    assert finalize_terminal_status_and_notify(
        task_id, TaskStatus.FAILED, cache_manager=cm, router=router,
    ) is True
    wechat.notify_task_status.assert_called_once()
    resolver = ViewTokenResolver(cm)
    assert resolver.get_view_data_by_token(old_view_token)["status"] == "failed"
    expiry = datetime.now(timezone.utc) + timedelta(days=181)

    records = []
    sink_id = loguru_logger.add(lambda message: records.append(message.record), level="INFO")
    try:
        assert cm.cleanup_task_status(retention_days=180, now=expiry) == 1
    finally:
        loguru_logger.remove(sink_id)

    assert cm.get_task_by_id(task_id) is None
    assert resolver.get_view_data_by_token(old_view_token) is None
    with sqlite3.connect(cm.db_path) as connection:
        row = connection.execute(
            "SELECT notified_at FROM task_terminal_notifications WHERE task_id = ?",
            (task_id,),
        ).fetchone()
    assert row is None
    abandoned = [
        record["message"] for record in records
        if "NOTIFY-ABANDONED-RETENTION" in record["message"]
    ]
    assert len(abandoned) == 1
    assert f"task_id={task_id}" in abandoned[0]
    assert "attempts=1" in abandoned[0]
    assert "channel_sent=" in abandoned[0]
    assert any("作废 1 条待投递终态通知记录" in record["message"] for record in records)

    wechat.notify_task_status.reset_mock()
    wechat.notify_task_status.return_value = True
    assert deliver_pending_terminal_notifications(cm, router=router) == 0
    wechat.notify_task_status.assert_not_called()

    new_task = cm.create_task(
        url=url,
        platform="youtube",
        media_id="expired-pending-media",
        notify_targets={"wechat": WECHAT_HOOK},
    )
    assert new_task["view_token"] != old_view_token
    cm.save_cache(
        platform="youtube",
        url=url,
        media_id="expired-pending-media",
        use_speaker_recognition=False,
        transcript_data="Fresh transcript after retention cleanup.",
        transcript_type="capswriter",
        title="Fresh transcript",
        author="",
        description="",
    )
    cm.update_task_status(new_task["task_id"], TaskStatus.PROCESSING)
    assert finalize_terminal_status_and_notify(
        new_task["task_id"], TaskStatus.SUCCESS, cache_manager=cm, router=router,
    ) is True
    assert resolver.get_view_data_by_token(old_view_token) is None
    new_view = resolver.get_view_data_by_token(new_task["view_token"])
    assert new_view["status"] == "success"
    assert new_view["transcript"] == "Fresh transcript after retention cleanup."


@pytest.mark.parametrize("entry_point", ["inline", "replay"])
def test_sqlite_task_read_failure_keeps_outbox_pending(cm, entry_point):
    wechat = _make_channel("wechat")
    router = _router_with([wechat])
    task_id = cm.create_task(
        url="https://example.test/unreadable-task",
        notify_targets={"wechat": WECHAT_HOOK},
    )["task_id"]
    cm.update_task_status(task_id, TaskStatus.PROCESSING)
    assert finalize_terminal_status_and_notify(
        task_id, TaskStatus.FAILED, cache_manager=cm, defer_delivery=True,
    ) is True

    def deny_task_read(action, table, *_):
        if action == sqlite3.SQLITE_READ and table == "task_status":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    connection = cm._get_connection()
    connection.set_authorizer(deny_task_read)
    records = []
    sink_id = loguru_logger.add(lambda message: records.append(message.record), level="ERROR")
    try:
        if entry_point == "inline":
            deliver_terminal_notification(task_id, TaskStatus.FAILED, cache_manager=cm, router=router)
        else:
            assert deliver_pending_terminal_notifications(cm, router=router) == 0
    finally:
        loguru_logger.remove(sink_id)
        connection.set_authorizer(None)

    assert _outbox_notified_at(cm, task_id) is None
    marker = (
        f"status notification failed (terminal already persisted): {task_id}"
        if entry_point == "inline"
        else f"NOTIFY_TARGETS_RESOLVE_FAILED task_id={task_id}"
    )
    assert any(marker in r["message"] for r in records)
    assert not any(f"NOTIFY-TASK-MISSING task_id={task_id}" in r["message"] for r in records)
    wechat.notify_task_status.assert_not_called()
    assert deliver_pending_terminal_notifications(cm, router=router) == 1
    wechat.notify_task_status.assert_called_once()
    assert _outbox_notified_at(cm, task_id) is not None


def test_inline_task_decode_error_is_logged_and_replayed(cm):
    wechat = _make_channel("wechat")
    router = _router_with([wechat])
    targets = {"wechat": WECHAT_HOOK}
    task_id = cm.create_task(
        url="https://example.test/corrupt-targets", notify_targets=targets,
    )["task_id"]
    cm.update_task_status(task_id, TaskStatus.PROCESSING)

    # Corrupt the row at the first delivery attempt, not during terminal archival.
    with sqlite3.connect(cm.db_path) as connection:
        connection.execute("""
            CREATE TRIGGER corrupt_targets_on_first_attempt
            AFTER UPDATE OF attempts ON task_terminal_notifications
            WHEN NEW.attempts = 1
            BEGIN
                UPDATE task_status SET notify_targets = '{' WHERE task_id = NEW.task_id;
            END
        """)

    records = []
    sink_id = loguru_logger.add(lambda message: records.append(message.record), level="ERROR")
    try:
        assert finalize_terminal_status_and_notify(
            task_id, TaskStatus.FAILED, cache_manager=cm, router=router,
        ) is True
    finally:
        loguru_logger.remove(sink_id)

    assert _outbox_notified_at(cm, task_id) is None
    wechat.notify_task_status.assert_not_called()
    assert any(
        record["message"] == f"status notification failed (terminal already persisted): {task_id}"
        and record["exception"] is not None
        and record["exception"].type is json.JSONDecodeError
        for record in records
    )

    with sqlite3.connect(cm.db_path) as connection:
        connection.execute(
            "UPDATE task_status SET notify_targets = ? WHERE task_id = ?",
            (json.dumps(targets), task_id),
        )
    assert deliver_pending_terminal_notifications(cm, router=router) == 1
    wechat.notify_task_status.assert_called_once()
    assert _outbox_notified_at(cm, task_id) is not None


def test_zero_declared_targets_settle_and_leave_replay(cm):
    wechat = _make_channel("wechat")
    feishu = _make_channel("feishu")
    router = _router_with([wechat, feishu])
    spy = MagicMock(side_effect=router.notify_task_status)
    router.notify_task_status = spy
    task_id = cm.create_task(
        url="https://example.test/silent",
        notify_targets={},
    )["task_id"]
    cm.update_task_status(task_id, TaskStatus.PROCESSING)

    assert finalize_terminal_status_and_notify(
        task_id, TaskStatus.SUCCESS, cache_manager=cm, router=router,
    ) is True
    assert _outbox_notified_at(cm, task_id) is not None
    spy.assert_called_once()
    assert spy.call_args.kwargs.get("webhooks") == {}
    wechat.notify_task_status.assert_not_called()
    feishu.notify_task_status.assert_not_called()
    spy.reset_mock()
    assert deliver_pending_terminal_notifications(cm, router=router) == 0
    spy.assert_not_called()
    wechat.notify_task_status.assert_not_called()
    feishu.notify_task_status.assert_not_called()


def test_all_declared_success_settles(cm):
    wechat = _make_channel("wechat")
    feishu = _make_channel("feishu")
    router = _router_with([wechat, feishu])
    task_id = cm.create_task(
        url="https://example.test/ok",
        notify_targets={"wechat": WECHAT_HOOK, "feishu": FEISHU_HOOK},
    )["task_id"]
    cm.update_task_status(task_id, TaskStatus.PROCESSING)

    assert finalize_terminal_status_and_notify(
        task_id, TaskStatus.SUCCESS, cache_manager=cm, router=router,
    ) is True
    assert _outbox_notified_at(cm, task_id) is not None
    wechat.notify_task_status.assert_called_once()
    feishu.notify_task_status.assert_called_once()
    assert _outbox_channel_sent(cm, task_id) == {"feishu": True, "wechat": True}


def test_missing_declared_key_in_result_is_not_accepted():
    assert _notification_accepted(
        {"feishu": True},
        declared_targets={"wechat": WECHAT_HOOK, "feishu": FEISHU_HOOK},
    ) is False
    assert _notification_accepted(
        {},
        declared_targets={"wechat": WECHAT_HOOK},
    ) is False
    assert _notification_accepted({}, declared_targets={}) is True
