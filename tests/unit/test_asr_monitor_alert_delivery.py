"""ASR 宕机/恢复告警的投递路径行为测试。

ASR 告警是全仓唯一的运维告警路径：``ASRMonitor._send_notification`` 取全局
router 并调用显式运维入口 ``send_ops_alert(message)``（C1 止血后租户通知
不再回落全局，运维告警是唯一允许使用 config.jsonc 全局 webhook 的路径）。

本文件锁定的可观察事实：
1. 宕机告警最终落到全局企微通道，且 router 收到的调用是显式运维入口
   ``send_ops_alert``（不再依赖隐式全局回落）；
2. 恢复通知同样落到全局企微通道；
3. 去抖窗口内的重复失败不再发送（注入时钟，不 sleep）。

4. ``asr_monitor`` 保持延迟导入 ``get_notification_router``（本文件的 patch
   目标依赖这一点，模块级绑定会让 patch 静默失效）。

全程零真实网络请求：底层企微 sender 被换成记录器；仓库级 autouse fixture 在
socket 层**阻断**指向非 loopback 的 AF_INET/AF_INET6 连接（``connect`` 与
``connect_ex`` 均直接抛异常），同时放行 DNS、loopback 与 Unix 域套接字。
"""

import inspect
import os
import shutil
import socket
import tempfile
from unittest.mock import patch

import pytest

from tests.conftest import _is_loopback
import video_transcript_api.utils.asr_monitor as asr_monitor_module
from video_transcript_api.utils.asr_monitor import ASRMonitor
from video_transcript_api.utils.notifications.router import NotificationRouter


ROUTER_MODULE = "video_transcript_api.utils.notifications.router"
NOTIFICATIONS_MODULE = "video_transcript_api.utils.notifications"
GLOBAL_WEBHOOK = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=GLOBAL-KEY"


class _RecordingSender:
    """替换 WechatNotifier：只记录被投递的内容，不发网络请求。"""

    def __init__(self, webhook):
        self.webhook = webhook
        self.calls = []

    def send_text(self, content, *args, **kwargs):
        self.calls.append(content)
        return True

    def send_markdown_v2(self, content, *args, **kwargs):
        self.calls.append(content)
        return True


class TestNetworkGuard:
    """守卫本身的行为：非 loopback 出站必须在 socket 层被阻断。"""

    def test_dns_to_non_loopback_host_is_allowed(self, no_outbound_network):
        guard = no_outbound_network
        with pytest.raises(socket.gaierror) as excinfo:
            socket.getaddrinfo("outbound-guard.invalid", 443)
        assert not isinstance(excinfo.value, AssertionError)
        assert guard.blocked == []

    @pytest.mark.parametrize("host", ["localhost", "", "0.0.0.0", "::"])
    def test_loopback_aliases_are_allowed(self, host, no_outbound_network):
        assert _is_loopback(host) is True

    def test_connect_to_non_loopback_ip_is_blocked_before_socket_connects(
        self, no_outbound_network
    ):
        guard = no_outbound_network
        guard.expect_blocks(1)

        with pytest.raises(AssertionError, match="outbound connect blocked"):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.connect(("183.47.100.66", 80))
        assert guard.blocked == ["connect:183.47.100.66"]
        # 守卫在真实 connect 之前抛错：这个非 loopback 目标没有被放过。
        # 按目标限定，不对 allowed 做整体相等断言（守卫是进程级的）。
        assert guard.connected_to("183.47.100.66") is False

        # 反向对照（已知会走到真实 connect 的输入）：loopback 放行，
        # 报的是内核层 ECONNREFUSED 而不是守卫的 AssertionError，
        # 证明上面那条确实是被守卫拦下、而不是别的原因失败。
        with pytest.raises(OSError) as excinfo:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.connect(("127.0.0.1", 1))
        assert "outbound connect blocked" not in str(excinfo.value)
        assert guard.connected_to("127.0.0.1") is True

    def test_connect_ex_to_non_loopback_ip_is_blocked_before_socket_connects(
        self, no_outbound_network
    ):
        guard = no_outbound_network
        guard.expect_blocks(1)

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            with pytest.raises(AssertionError, match="outbound connect_ex blocked"):
                sock.connect_ex(("183.47.100.66", 80))

        assert guard.blocked == ["connect_ex:183.47.100.66"]

    def test_ipv6_loopback_is_allowed(self, no_outbound_network):
        guard = no_outbound_network
        assert _is_loopback("::1") is True

        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as server:
            server.bind(("::1", 0))
            server.listen(1)
            port = server.getsockname()[1]
            with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as client:
                client.connect(("::1", port))
            accepted, _ = server.accept()
            accepted.close()

        assert guard.connected_to("::1") is True

    def test_unix_domain_socket_is_not_blocked(self, no_outbound_network):
        """Unix-domain sockets are local IPC, not outbound network."""
        guard = no_outbound_network
        tmpdir = tempfile.mkdtemp(prefix="og-")
        sock_path = os.path.join(tmpdir, "s")
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                server.bind(sock_path)
                server.listen(1)
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.connect(sock_path)
                accepted, _ = server.accept()
                accepted.close()
            assert guard.blocked == []
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


@pytest.fixture
def global_alert_env():
    """真实 NotificationRouter（只含全局企微通道），底层 sender 换成记录器。

    返回 (router, sender, router_send_calls)；``router_send_calls`` 记录
    ``send_text`` 收到的实参，用来观察 asr_monitor 是否传了 per-user 覆盖。
    """
    config = {"wechat": {"webhook": GLOBAL_WEBHOOK}}
    sender = _RecordingSender(GLOBAL_WEBHOOK)
    router_send_calls = []

    with patch(f"{ROUTER_MODULE}.load_config", return_value=config):
        router = NotificationRouter()
    # 用记录器替换真实企微 sender（WeComChannel 是 router 唯一的企微通道）
    router.channels[0]._notifier = sender

    real_send_ops_alert = router.send_ops_alert

    def spy_send_ops_alert(content, *args, **kwargs):
        router_send_calls.append(((content,) + tuple(args), kwargs))
        return real_send_ops_alert(content, *args, **kwargs)

    router.send_ops_alert = spy_send_ops_alert

    with patch(f"{NOTIFICATIONS_MODULE}.get_notification_router", return_value=router):
        yield router, sender, router_send_calls


def _monitor(notifier=None, debounce_seconds=1800):
    return ASRMonitor(
        services={"CapsWriter": "ws://localhost:10001"},
        check_interval=1,
        failure_threshold=3,
        debounce_seconds=debounce_seconds,
        notifier=notifier,
    )


class TestAlertDeliveryTarget:
    """宕机告警 / 恢复通知的收件方 = config.jsonc 的全局企微 webhook。"""

    def test_down_alert_targets_global_wecom_webhook(self, global_alert_env):
        router, sender, router_send_calls = global_alert_env
        monitor = _monitor()

        for _ in range(3):
            monitor._handle_check_result("CapsWriter", "ws://localhost:10001", False)

        # 送到全局企微通道（router 真的 dispatch 到了该通道的 sender）
        assert len(sender.calls) == 1
        assert "CapsWriter" in sender.calls[0]

        # 走显式运维入口：asr_monitor 调 send_ops_alert，不传 per-user 覆盖；
        # 通道自身持有的 webhook 正是 config.jsonc 的全局 key。
        assert len(router_send_calls) == 1
        args, kwargs = router_send_calls[0]
        assert len(args) == 1 and "CapsWriter" in args[0]
        assert kwargs == {}
        assert sender.webhook == GLOBAL_WEBHOOK

    def test_recovery_alert_targets_global_wecom_webhook(self, global_alert_env):
        router, sender, router_send_calls = global_alert_env
        monitor = _monitor()

        for _ in range(3):
            monitor._handle_check_result("CapsWriter", "ws://localhost:10001", False)
        monitor._handle_check_result("CapsWriter", "ws://localhost:10001", True)

        assert len(sender.calls) == 2
        assert "恢复" in sender.calls[1]

        args, kwargs = router_send_calls[1]
        assert len(args) == 1 and "恢复" in args[0]
        assert kwargs == {}


class TestPatchTargetReliability:
    """本文件的 patch 目标依赖 asr_monitor 的延迟导入。

    ``_send_notification`` 在函数体内 ``from .notifications import
    get_notification_router``，所以 patch
    ``video_transcript_api.utils.notifications.get_notification_router``
    能生效。若有人改成模块级绑定，本文件的 patch 会静默失效退化为假绿，
    这条测试负责把它变红。
    """

    def test_no_module_level_get_notification_router_binding(self):
        assert "get_notification_router" not in vars(asr_monitor_module)

    def test_delayed_import_is_what_makes_the_patch_effective(self):
        # 延迟导入的函数源码里能看到实际取 router 的那一行
        src = inspect.getsource(ASRMonitor._send_notification)
        assert "from .notifications import get_notification_router" in src
        assert "self.notifier.send_ops_alert(message)" in src

    def test_ops_alert_entry_is_named_send_ops_alert(self):
        """租户/运维分区锁：asr_monitor 必须走显式 send_ops_alert 入口，
        不允许再借用租户方法 send_text（那是 C1 止血要堵的隐式回落形态）。"""
        src = inspect.getsource(ASRMonitor._send_notification)
        assert "send_ops_alert" in src
        assert "send_text(message)" not in src


class TestDebounce:
    """去抖窗口内的重复失败不再发送。"""

    def test_repeat_failure_within_debounce_is_not_sent(self, global_alert_env, monkeypatch):
        router, sender, router_send_calls = global_alert_env
        monitor = _monitor(debounce_seconds=1800)

        clock = {"now": 1_000_000.0}
        monkeypatch.setattr(
            "video_transcript_api.utils.asr_monitor.time.time", lambda: clock["now"]
        )

        for _ in range(3):
            monitor._handle_check_result("CapsWriter", "ws://localhost:10001", False)
        assert len(sender.calls) == 1

        # 去抖窗口内继续失败：不发送
        clock["now"] += 600
        monitor._handle_check_result("CapsWriter", "ws://localhost:10001", False)
        assert len(sender.calls) == 1

        # 越过窗口后再次达到阈值：恢复发送
        clock["now"] += 1800
        monitor._handle_check_result("CapsWriter", "ws://localhost:10001", False)
        assert len(sender.calls) == 2


def test_asr_alert_and_errors_redact_endpoint(monkeypatch):
    from video_transcript_api.utils.asr_monitor import redact_asr_endpoint, resolve_asr_endpoint
    url = "wss://user:password@asr.example:443/path/PATHSECRET?token=SECRET#fragment"
    assert redact_asr_endpoint(url) == "wss://asr.example:443"
    for bad in ("ws://asr.example/a b", "ws://asr.example/a\nsecret", "ws://asr.example/a\x00"):
        with pytest.raises(ValueError):
            resolve_asr_endpoint("capswriter", bad)
    monitor = ASRMonitor(services={}, notifier=None)
    messages = []
    monkeypatch.setattr(monitor, "_send_notification", lambda message: messages.append(message) or True)
    monitor._maybe_send_alert("CapsWriter", url, 3)
    monitor._send_recovery_alert("CapsWriter", url)
    assert len(messages) == 2
    assert all("wss://asr.example:443" in message and "SECRET" not in message and "password" not in message and "PATHSECRET" not in message for message in messages)


def test_capswriter_client_rejects_disabled_configuration(monkeypatch):
    from video_transcript_api.transcriber import capswriter_client
    monkeypatch.setattr(capswriter_client, "load_config", lambda: {"capswriter": {"enabled": False}})
    with pytest.raises(RuntimeError, match="asr-endpoint-disabled"):
        capswriter_client.CapsWriterClient()


def test_capswriter_failure_detail_redacts_endpoint(monkeypatch, tmp_path):
    from video_transcript_api.transcriber import capswriter_client
    url = "wss://asr.example:443/path/PATHSECRET?token=SECRET"
    monkeypatch.setattr(capswriter_client, "load_config", lambda: {"capswriter": {"server_url": url}})
    def fail(*args, **kwargs):
        raise ValueError(f"connection failed: {url}")
    monkeypatch.setattr(capswriter_client, "transcribe_file_sync", fail)
    client = capswriter_client.CapsWriterClient(output_dir=str(tmp_path), max_retries=1)
    messages = []
    monkeypatch.setattr(client, "log", lambda message, *args: messages.append(message))
    success, _ = client.transcribe_file(str(tmp_path / "audio.wav"), output_base="audio")
    assert not success
    assert "wss://asr.example:443" in client.last_failure_detail
    assert "SECRET" not in client.last_failure_detail
    assert "PATHSECRET" not in client.last_failure_detail
    assert all("SECRET" not in message for message in messages)
