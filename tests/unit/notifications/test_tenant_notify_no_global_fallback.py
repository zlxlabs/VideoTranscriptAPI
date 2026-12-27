"""C1 stop-leak invariants: tenant notifications never reach global webhooks.

Invariant table comes from docs/sessions/notify-redesign-261110/design.md
("C1 stop-leak" + invariants 1-7). Every test asserts the real HTTP boundary:
WeCom POSTs come from the real notifier worker subprocess to a temporary
loopback HTTP server; Feishu POSTs are stubbed at its in-process sender. No
test may assert only an internal dict.
"""

import importlib
import json
import sqlite3
import threading
from functools import partial
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from wecom_notifier import FeishuNotifier, WeComNotifier
from wecom_notifier.platforms.feishu import sender as feishu_sender

from tests.unit.notifications._fast_queue import (
    assert_fast_queues,
    patch_notifier_queues,
)

from src.video_transcript_api.api.services.terminal_status import (
    deliver_pending_terminal_notifications,
    deliver_terminal_notification,
    finalize_terminal_status_and_notify,
)
from src.video_transcript_api.cache.cache_manager import CacheManager
from src.video_transcript_api.utils.notifications.router import NotificationRouter
from src.video_transcript_api.utils.task_status import TaskStatus


CHANNEL_MODULE = "src.video_transcript_api.utils.notifications.channel"
ROUTER_MODULE = "src.video_transcript_api.utils.notifications.router"
WECHAT_MODULE = "src.video_transcript_api.utils.notifications.wechat"
GLOBAL_FEISHU = "https://open.feishu.cn/open-apis/bot/v2/hook/global-fake"
TENANT_FEISHU = "https://open.feishu.cn/open-apis/bot/v2/hook/tenant-fake"


@pytest.fixture
def http_boundary(monkeypatch, assert_webhook_posts):
    """Real router/channels/queues with a recording HTTP boundary.

    Global config declares both group webhooks; the tenant webhooks are
    distinct URLs so a leak to the global group is observable.
    """
    records = []
    condition = threading.Condition()

    class WeComHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            host, port = self.server.server_address
            with condition:
                records.append(f"http://{host}:{port}{self.path}")
                condition.notify_all()
            body = json.dumps({"errcode": 0, "errmsg": "ok"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

    server = HTTPServer(("127.0.0.1", 0), WeComHandler)
    server_thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True,
    )
    server_thread.start()
    host, port = server.server_address
    endpoint = f"http://{host}:{port}/cgi-bin/webhook/send"
    webhooks = {
        "global": {
            "wechat": f"{endpoint}?key=global-fake",
            "feishu": GLOBAL_FEISHU,
        },
        "tenant": {
            "wechat": f"{endpoint}?key=tenant-fake",
            "feishu": TENANT_FEISHU,
        },
    }
    config = {
        "wechat": {"webhook": webhooks["global"]["wechat"]},
        "feishu": {"webhook": GLOBAL_FEISHU, "secret": None},
    }

    class Response:
        status_code = 200

        def __init__(self, body):
            self.body = body

        def json(self):
            return self.body

    def post(url, *, json, **_kwargs):
        with condition:
            records.append(url)
            condition.notify_all()
        return Response({"code": 0, "msg": "ok"})

    def wait_for_any(timeout):
        with condition:
            return condition.wait_for(lambda: bool(records), timeout=timeout)

    for module_name in (
        "src.video_transcript_api.utils.outbound_request_policy",
        "video_transcript_api.utils.outbound_request_policy",
    ):
        policy = importlib.import_module(module_name)
        monkeypatch.setattr(policy, "assert_official_webhook", lambda _url: None)
    monkeypatch.setattr(feishu_sender.requests, "post", post)
    monkeypatch.setattr(f"{ROUTER_MODULE}.load_config", lambda: config)
    monkeypatch.setattr(f"{CHANNEL_MODULE}.load_config", lambda: config)
    monkeypatch.setattr(f"{WECHAT_MODULE}.load_config", lambda: config)
    monkeypatch.setattr(
        "src.video_transcript_api.utils.logging.load_config", lambda: config,
    )

    patch_notifier_queues(monkeypatch)

    class RecordingWeComNotifier(WeComNotifier):
        def _send_message(self, webhook_url, message, async_send):
            result = super()._send_message(webhook_url, message, async_send)
            manager = self.webhook_managers.get(webhook_url)
            if manager is not None:
                manager.results = getattr(manager, "results", {})
                manager.results[result.message_id] = result
            return result

    class RecordingFeishuNotifier(FeishuNotifier):
        def _send_message(self, webhook_url, message, async_send=True):
            result = super()._send_message(webhook_url, message, async_send)
            manager = self._managers.get(webhook_url)
            if manager is not None:
                manager.results = getattr(manager, "results", {})
                manager.results[result.message_id] = result
            return result

    wecom_notifier = RecordingWeComNotifier(max_retries=0)
    feishu_notifier = RecordingFeishuNotifier(max_retries=0)
    monkeypatch.setattr(f"{WECHAT_MODULE}._get_global_notifier", lambda: wecom_notifier)
    monkeypatch.setattr(
        f"{CHANNEL_MODULE}._get_global_feishu_notifier", lambda: feishu_notifier,
    )

    yield {
        "router": NotificationRouter(),
        "records": records,
        "wait_for_any": wait_for_any,
        "webhooks": webhooks,
        "assert_posts": partial(
            assert_webhook_posts, condition, records, wecom_notifier, feishu_notifier,
        ),
        "config": config,
    }

    assert_fast_queues(wecom_notifier, feishu_notifier)
    wecom_notifier.stop_all()
    feishu_notifier.stop_all()
    server.shutdown()
    server.server_close()
    server_thread.join(timeout=5)


@pytest.fixture
def cm(tmp_path):
    manager = CacheManager(cache_dir=str(tmp_path / "cache"))
    yield manager
    manager.close()


def _persist_pending_terminal(
    cm, status=TaskStatus.SUCCESS, notify_targets=None, **create_kwargs,
):
    created = cm.create_task(
        url="https://example.test/clip", notify_targets=notify_targets, **create_kwargs
    )
    task_id = created["task_id"]
    cm.update_task_status(task_id, TaskStatus.PROCESSING)
    assert finalize_terminal_status_and_notify(
        task_id, status, cache_manager=cm, defer_delivery=True,
    ) is True
    return task_id


# ---------------------------------------------------------------------------
# Invariant 1 / 1b: tenant methods with empty vs declared webhooks.
# ---------------------------------------------------------------------------

TENANT_METHODS = (
    lambda router, webhooks: router.send_text("hello", webhooks=webhooks),
    lambda router, webhooks: router.send_rich("## hello", webhooks=webhooks),
    lambda router, webhooks: router.notify_task_status(
        url="https://example.test/clip", status="started", webhooks=webhooks,
        task_id="task_abcdef0123456789",
    ),
    lambda router, webhooks: router.send_view_link(
        title="clip", view_token="tok", webhooks=webhooks,
        task_id="task_abcdef0123456789",
    ),
    lambda router, webhooks: router.send_long_text(
        title="clip", url="https://example.test/clip", text="body",
        webhooks=webhooks,
    ),
)


def test_router_tenant_methods_with_empty_webhooks_request_no_global_url(
    http_boundary,
):
    """Invariant 1: non-legacy tenant, webhooks={} -> zero global HTTP calls."""
    router = http_boundary["router"]
    for call in TENANT_METHODS:
        result = call(router, {})
        assert result == {}, result
    assert http_boundary["wait_for_any"](timeout=0.3) is False
    assert http_boundary["records"] == []


def test_router_tenant_methods_with_declared_feishu_request_only_that_url(
    http_boundary,
):
    """Invariant 1b: webhooks={"feishu": X} -> exactly X is requested, the
    global wechat group stays silent (positive control: no blanket muting)."""
    router = http_boundary["router"]
    tenant_feishu = http_boundary["webhooks"]["tenant"]["feishu"]
    for call in TENANT_METHODS:
        result = call(router, {"feishu": tenant_feishu})
        assert result == {"feishu": True}, result
    http_boundary["assert_posts"]({tenant_feishu: len(TENANT_METHODS)})


def test_router_channels_initialized_without_global_webhooks(monkeypatch):
    """Channel enablement no longer depends on global config webhooks."""
    monkeypatch.setattr(
        f"{ROUTER_MODULE}.load_config", lambda: {"wechat": {}, "feishu": {}},
    )
    router = NotificationRouter()
    assert [channel.name for channel in router.channels] == ["wechat", "feishu"]


# ---------------------------------------------------------------------------
# Invariant 2: no global feishu config, user feishu still delivered.
# ---------------------------------------------------------------------------

def test_user_feishu_target_reaches_http_boundary_without_global_feishu_config(
    http_boundary, monkeypatch,
):
    webhooks = http_boundary["webhooks"]
    config = {"wechat": {"webhook": webhooks["global"]["wechat"]}, "feishu": {}}
    monkeypatch.setattr(f"{ROUTER_MODULE}.load_config", lambda: config)
    monkeypatch.setattr(f"{CHANNEL_MODULE}.load_config", lambda: config)
    monkeypatch.setattr(f"{WECHAT_MODULE}.load_config", lambda: config)
    router = NotificationRouter()

    result = router.send_rich(
        "## body", webhooks={"feishu": webhooks["tenant"]["feishu"]},
    )

    assert result == {"feishu": True}
    http_boundary["assert_posts"]({webhooks["tenant"]["feishu"]: 1})


# ---------------------------------------------------------------------------
# Invariant 3: zero-target terminal notice processed once, never retried.
# ---------------------------------------------------------------------------

def test_zero_target_terminal_notice_is_processed_once_across_replay_and_restart(
    cm, http_boundary,
):
    """An explicit empty target object is permanently silent across replays."""
    task_id = _persist_pending_terminal(cm, notify_targets={})

    assert deliver_pending_terminal_notifications(
        cm, router=http_boundary["router"],
    ) == 0
    assert cm.is_terminal_notification_pending(task_id) is False
    assert http_boundary["wait_for_any"](timeout=0.3) is False

    # More replay rounds and a simulated restart (fresh router) stay silent:
    # the row is gone from the eligible list, so no retry loop spins.
    for _ in range(3):
        assert deliver_pending_terminal_notifications(
            cm, router=http_boundary["router"],
        ) == 0
    assert deliver_pending_terminal_notifications(
        cm, router=NotificationRouter(),
    ) == 0
    with sqlite3.connect(cm.db_path) as connection:
        notified_at, attempts = connection.execute(
            "SELECT notified_at, attempts FROM task_terminal_notifications"
            " WHERE task_id = ?",
            (task_id,),
        ).fetchone()
    assert notified_at is not None
    assert attempts == 1
    assert http_boundary["records"] == []


# ---------------------------------------------------------------------------
# Invariant 4: one rejected declared channel keeps the whole notice unaccepted.
# ---------------------------------------------------------------------------

def test_rejected_declared_channel_keeps_outbox_row_pending(cm, http_boundary):
    task_id = _persist_pending_terminal(
        cm, notify_targets=dict(http_boundary["webhooks"]["tenant"])
    )
    feishu_channel = next(
        channel for channel in http_boundary["router"].channels
        if channel.name == "feishu"
    )
    # Channel-level rejection: send_rich returning False is exactly the
    # "not accepted" signal FeishuChannel produces when the notifier refuses.
    feishu_channel.send_rich = lambda *args, **kwargs: False

    deliver_terminal_notification(
        task_id,
        TaskStatus.SUCCESS,
        cache_manager=cm,
        router=http_boundary["router"],
    )

    assert cm.is_terminal_notification_pending(task_id) is True
    with sqlite3.connect(cm.db_path) as connection:
        notified_at = connection.execute(
            "SELECT notified_at FROM task_terminal_notifications WHERE task_id = ?",
            (task_id,),
        ).fetchone()[0]
    assert notified_at is None


# ---------------------------------------------------------------------------
# Invariant 5: ASR monitor ops alerts explicitly request the global webhook.
# ---------------------------------------------------------------------------

def test_asr_monitor_alert_requests_global_webhook_url(http_boundary, monkeypatch):
    from src.video_transcript_api.utils import notifications as notifications_module
    from src.video_transcript_api.utils.asr_monitor import ASRMonitor

    # ASRMonitor resolves its notifier lazily via get_notification_router; bind
    # it to this fixture's router so the test does not depend on the module
    # singleton's prior initialization state.
    monkeypatch.setattr(
        notifications_module, "get_notification_router",
        lambda: http_boundary["router"],
    )
    monitor = ASRMonitor(
        services={"CapsWriter": "ws://localhost:10001"},
        check_interval=1,
        failure_threshold=3,
        debounce_seconds=1800,
    )
    for _ in range(3):
        monitor._handle_check_result("CapsWriter", "ws://localhost:10001", False)

    http_boundary["assert_posts"](
        {url: 1 for url in http_boundary["webhooks"]["global"].values()}
    )


# ---------------------------------------------------------------------------
# Invariant 6: replay uses the submission-time destination snapshot.
# ---------------------------------------------------------------------------

def test_replay_ignores_later_user_configuration_changes(
    cm, http_boundary, monkeypatch,
):
    from src.video_transcript_api.api import context

    webhooks = http_boundary["webhooks"]
    task_id = _persist_pending_terminal(
        cm, submitted_by="user-9", notify_targets={"feishu": webhooks["tenant"]["feishu"]},
    )
    user_manager = type("UM", (), {})()
    user_manager.get_user_by_id = lambda _user_id: {
        "user_id": "user-9", "is_legacy": False,
        "wechat_webhook": webhooks["global"]["wechat"],
        "feishu_webhook": webhooks["global"]["feishu"],
    }
    runtime = type("RT", (), {})()
    runtime.user_manager = user_manager
    monkeypatch.setattr(context, "get_runtime", lambda: runtime)

    assert deliver_pending_terminal_notifications(
        cm, router=http_boundary["router"],
    ) == 1
    # Success sends the full status and a separate share receipt.
    http_boundary["assert_posts"]({webhooks["tenant"]["feishu"]: 2})
    assert cm.is_terminal_notification_pending(task_id) is False


# ---------------------------------------------------------------------------
# Invariant 7: legacy_user keeps the global targets.
# ---------------------------------------------------------------------------

def test_legacy_user_replay_keeps_global_webhook_targets(
    cm, http_boundary, monkeypatch,
):
    from src.video_transcript_api.api import context
    from src.video_transcript_api.api.services import terminal_status

    webhooks = http_boundary["webhooks"]
    task_id = _persist_pending_terminal(
        cm, submitted_by="legacy_user", notify_targets={},
    )
    with cm._get_cursor() as cursor:
        cursor.execute(
            "UPDATE task_status SET notify_targets = NULL WHERE task_id = ?",
            (task_id,),
        )
    user_manager = type("UM", (), {})()
    user_manager.get_user_by_id = lambda _user_id: {
        "user_id": "legacy_user", "is_legacy": True,
        "wechat_webhook": webhooks["global"]["wechat"],
        "feishu_webhook": webhooks["global"]["feishu"],
    }
    runtime = type("RT", (), {})()
    runtime.user_manager = user_manager
    monkeypatch.setattr(context, "get_runtime", lambda: runtime)

    targets = terminal_status._task_notify_targets(
        cm.get_task_by_id(task_id),
    )
    assert targets == dict(webhooks["global"])

    def deliver():
        return deliver_pending_terminal_notifications(
            cm, router=http_boundary["router"],
        )

    assert deliver() == 1
    assert deliver() == 0
    # Full status and short receipt are two distinct sends on each channel.
    http_boundary["assert_posts"]({k: 2 for k in webhooks["global"].values()})
    assert cm.is_terminal_notification_pending(task_id) is False
