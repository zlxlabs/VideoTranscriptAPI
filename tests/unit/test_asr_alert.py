"""
ASR monitor alert unit tests.

Covers:
- Alert trigger after N consecutive failures
- Debounce (no repeat alert within 30 min)
- Recovery notification after service comes back
- Service check logic

All console output must be in English only (no emoji, no Chinese).
"""

import os
import sys
import time
from unittest.mock import MagicMock, patch

import pytest


from video_transcript_api.utils.asr_monitor import ASRMonitor


@pytest.fixture
def mock_notifier():
    """Create a mock notifier with explicit delivery success map."""
    notifier = MagicMock()
    notifier.send_ops_alert.return_value = {"wechat": True}
    return notifier


@pytest.fixture
def monitor(mock_notifier):
    """Create an ASRMonitor with test configuration."""
    return ASRMonitor(
        services={"TestASR": "ws://localhost:9999"},
        check_interval=1,
        failure_threshold=3,
        debounce_seconds=60,
        notifier=mock_notifier,
    )


class TestAlertTrigger:
    """Verify alert trigger after consecutive failures."""

    def test_no_alert_below_threshold(self, monitor, mock_notifier):
        """Should not alert if failure count is below threshold."""
        # Simulate 2 failures (below threshold of 3)
        monitor._handle_check_result("TestASR", "ws://localhost:9999", False)
        monitor._handle_check_result("TestASR", "ws://localhost:9999", False)

        mock_notifier.send_ops_alert.assert_not_called()

    def test_alert_at_threshold(self, monitor, mock_notifier):
        """Should alert when failure count reaches threshold."""
        for _ in range(3):
            monitor._handle_check_result("TestASR", "ws://localhost:9999", False)

        mock_notifier.send_ops_alert.assert_called_once()
        alert_msg = mock_notifier.send_ops_alert.call_args[0][0]
        assert "TestASR" in alert_msg
        assert "3" in alert_msg  # failure count

    def test_counter_resets_on_success(self, monitor, mock_notifier):
        """Success should reset failure counter."""
        # 2 failures
        monitor._handle_check_result("TestASR", "ws://localhost:9999", False)
        monitor._handle_check_result("TestASR", "ws://localhost:9999", False)
        # 1 success resets
        monitor._handle_check_result("TestASR", "ws://localhost:9999", True)
        # 2 more failures (still below threshold)
        monitor._handle_check_result("TestASR", "ws://localhost:9999", False)
        monitor._handle_check_result("TestASR", "ws://localhost:9999", False)

        mock_notifier.send_ops_alert.assert_not_called()


class TestDebounce:
    """Verify alert debounce mechanism."""

    def test_debounce_prevents_repeat_alert(self, monitor, mock_notifier):
        """Should not send repeat alert within debounce period."""
        # Trigger first alert
        for _ in range(3):
            monitor._handle_check_result("TestASR", "ws://localhost:9999", False)

        assert mock_notifier.send_ops_alert.call_count == 1

        # More failures should not trigger another alert (within debounce)
        for _ in range(3):
            monitor._handle_check_result("TestASR", "ws://localhost:9999", False)

        assert mock_notifier.send_ops_alert.call_count == 1  # Still just 1

    def test_alert_after_debounce_period(self, monitor, mock_notifier):
        """Should send alert again after debounce period expires."""
        # Trigger first alert
        for _ in range(3):
            monitor._handle_check_result("TestASR", "ws://localhost:9999", False)

        assert mock_notifier.send_ops_alert.call_count == 1

        # Simulate debounce expiry
        monitor._last_alert_time["TestASR"] = time.time() - 61  # Past 60s debounce

        # More failures should now trigger
        for _ in range(3):
            monitor._handle_check_result("TestASR", "ws://localhost:9999", False)

        assert mock_notifier.send_ops_alert.call_count == 2


class TestRecoveryNotification:
    """Verify recovery notification."""

    def test_recovery_after_down(self, monitor, mock_notifier):
        """Should send recovery notification when service comes back."""
        # Service goes down
        for _ in range(3):
            monitor._handle_check_result("TestASR", "ws://localhost:9999", False)

        assert mock_notifier.send_ops_alert.call_count == 1  # Down alert

        # Service comes back
        monitor._handle_check_result("TestASR", "ws://localhost:9999", True)

        assert mock_notifier.send_ops_alert.call_count == 2  # Recovery alert
        recovery_msg = mock_notifier.send_ops_alert.call_args[0][0]
        assert "recovery" in recovery_msg.lower() or "恢复" in recovery_msg

    def test_no_recovery_if_never_down(self, monitor, mock_notifier):
        """Should not send recovery if service was never down."""
        monitor._handle_check_result("TestASR", "ws://localhost:9999", True)
        mock_notifier.send_ops_alert.assert_not_called()


class TestServiceCheck:
    """Verify service connectivity check.

    Note: the connectivity-level cases (real WS handshake, TCP-only false
    positive, unreachable port) live in ``test_asr_monitor_ws_probe.py``.
    Here we only cover the trivially-mockable unreachable-host case.
    """

    def test_service_unreachable_no_raise(self, monitor):
        """Probing a closed port must return False, not raise."""
        # 127.0.0.1:1 is reserved/closed; the probe should fail fast.
        assert monitor.check_service("TestASR", "ws://127.0.0.1:1") is False

    def test_start_and_stop(self, monitor):
        """Monitor should start and stop cleanly."""
        monitor.start()
        assert monitor._running is True
        monitor_thread = monitor._thread
        monitor.stop()
        assert monitor._running is False
        monitor_thread.join(timeout=10)
        assert not monitor_thread.is_alive(), (
            "ASR monitor thread failed to exit during teardown"
        )


class TestAlertDeliveryResult:
    """#459: ASRMonitor must consume send_ops_alert result map before logging sent or updating debounce."""

    @pytest.mark.parametrize(
        "delivery_result",
        [{}, {"wechat": False}, {"wechat": False, "feishu": False}],
    )
    def test_failed_or_empty_delivery_does_not_log_sent_or_update_debounce(
        self, monitor, mock_notifier, delivery_result
    ):
        mock_notifier.send_ops_alert.return_value = delivery_result
        mock_logger = MagicMock()

        with patch("video_transcript_api.utils.asr_monitor.logger", mock_logger):
            for _ in range(3):
                monitor._handle_check_result("TestASR", "ws://localhost:9999", False)

            assert mock_notifier.send_ops_alert.call_count == 1
            assert "TestASR" not in monitor._last_alert_time
            error_messages = [call.args[0] for call in mock_logger.error.call_args_list]
            assert not any("ASR alert sent" in msg for msg in error_messages)
            assert any("failed" in msg.lower() or "no successful" in msg.lower() for msg in error_messages)

            # Next probe failure must still attempt alert because debounce was not updated
            monitor._handle_check_result("TestASR", "ws://localhost:9999", False)
            assert mock_notifier.send_ops_alert.call_count == 2

            # Once at least one channel succeeds, sent is logged and subsequent failures debounce
            mock_notifier.send_ops_alert.return_value = {"wechat": True, "feishu": False}
            monitor._handle_check_result("TestASR", "ws://localhost:9999", False)
            assert mock_notifier.send_ops_alert.call_count == 3
            assert "TestASR" in monitor._last_alert_time
            error_messages = [call.args[0] for call in mock_logger.error.call_args_list]
            assert any("ASR alert sent" in msg for msg in error_messages)

            monitor._handle_check_result("TestASR", "ws://localhost:9999", False)
            assert mock_notifier.send_ops_alert.call_count == 3

    @pytest.mark.parametrize("delivery_result", [{}, {"wechat": False}])
    def test_recovery_alert_delivery_map_gates_sent_log(
        self, monitor, mock_notifier, delivery_result
    ):
        for _ in range(3):
            monitor._handle_check_result("TestASR", "ws://localhost:9999", False)
        original_ts = monitor._last_alert_time["TestASR"]

        mock_notifier.send_ops_alert.return_value = delivery_result
        mock_logger = MagicMock()

        with patch("video_transcript_api.utils.asr_monitor.logger", mock_logger):
            monitor._handle_check_result("TestASR", "ws://localhost:9999", True)

        info_messages = [call.args[0] for call in mock_logger.info.call_args_list]
        error_messages = [call.args[0] for call in mock_logger.error.call_args_list]
        assert not any("ASR recovery alert sent" in msg for msg in info_messages)
        assert any("failed" in msg.lower() or "no successful" in msg.lower() for msg in error_messages)
        assert monitor._last_alert_time["TestASR"] == original_ts

        # Contrast: when a subsequent outage recovers and at least one channel returns True, sent is logged
        mock_notifier.send_ops_alert.return_value = {"wechat": True}
        monitor._last_alert_time.pop("TestASR", None)
        for _ in range(3):
            monitor._handle_check_result("TestASR", "ws://localhost:9999", False)

        mock_notifier.send_ops_alert.return_value = {"wechat": False, "feishu": True}
        mock_logger.reset_mock()
        with patch("video_transcript_api.utils.asr_monitor.logger", mock_logger):
            monitor._handle_check_result("TestASR", "ws://localhost:9999", True)

        info_messages = [call.args[0] for call in mock_logger.info.call_args_list]
        assert any("ASR recovery alert sent" in msg for msg in info_messages)
