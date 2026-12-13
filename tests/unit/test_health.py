"""
Health check endpoint unit tests.

Covers:
- SQLite health check
- Disk space check
- TCP port check (fallback)
- Overall health status aggregation

All console output must be in English only (no emoji, no Chinese).
"""

import os
import sys
from unittest.mock import patch, MagicMock

import pytest


from video_transcript_api.api.routes.health import (
    _check_sqlite,
    _check_disk_space,
    _check_tcp_port,
)


class TestSQLiteHealthCheck:
    """Verify SQLite health check."""

    @patch("video_transcript_api.api.routes.health.get_cache_manager")
    def test_sqlite_healthy(self, mock_cm):
        """SQLite check should return healthy when DB is accessible."""
        mock_instance = MagicMock()
        mock_instance.db_path = ":memory:"
        mock_cm.return_value = mock_instance

        result = _check_sqlite()
        assert result["healthy"] is True

    @patch("video_transcript_api.api.routes.health.get_cache_manager")
    def test_sqlite_unhealthy(self, mock_cm):
        """SQLite check should return unhealthy on error."""
        mock_cm.side_effect = Exception("db locked")

        result = _check_sqlite()
        assert result["healthy"] is False
        assert "error" in result


class TestDiskSpaceCheck:
    """Verify disk space check."""

    def test_disk_space_returns_result(self):
        """Disk space check should return a valid result."""
        result = _check_disk_space()
        assert "healthy" in result
        assert "free_gb" in result
        assert isinstance(result["free_gb"], float)

    @patch("video_transcript_api.api.routes.health.os.statvfs")
    def test_disk_space_low(self, mock_statvfs):
        """Low disk space should return unhealthy."""
        mock_stat = MagicMock()
        mock_stat.f_bavail = 100  # Very low
        mock_stat.f_frsize = 4096
        mock_statvfs.return_value = mock_stat

        result = _check_disk_space()
        assert result["healthy"] is False
        assert "low disk space" in result.get("error", "")


class TestTCPPortCheck:
    """Verify TCP port fallback check."""

    @patch("socket.socket")
    def test_port_reachable(self, mock_socket_cls):
        """Reachable port should return healthy."""
        mock_sock = MagicMock()
        mock_sock.connect_ex.return_value = 0
        mock_socket_cls.return_value = mock_sock

        result = _check_tcp_port("ws://localhost:6016", "CapsWriter")
        assert result["healthy"] is True

    @patch("socket.socket")
    def test_port_unreachable(self, mock_socket_cls):
        """Unreachable port should return unhealthy."""
        mock_sock = MagicMock()
        mock_sock.connect_ex.return_value = 111  # Connection refused
        mock_socket_cls.return_value = mock_sock

        result = _check_tcp_port("ws://localhost:9999", "FunASR")
        assert result["healthy"] is False
        assert "unreachable" in result.get("error", "")


class TestSQLiteConnectionClosure:
    """#385: SQLite health check must close cursor/connection even when query raises."""

    @patch("video_transcript_api.api.routes.health.sqlite3.connect")
    @patch("video_transcript_api.api.routes.health.get_cache_manager")
    def test_sqlite_closes_connection_when_query_raises(self, mock_cm, mock_connect):
        import sqlite3

        mock_instance = MagicMock()
        mock_instance.db_path = ":memory:"
        mock_cm.return_value = mock_instance

        mock_cursor = MagicMock()
        mock_cursor.execute.side_effect = sqlite3.OperationalError("query exploded")
        mock_conn = MagicMock()
        mock_conn.cursor.return_value = mock_cursor
        mock_connect.return_value = mock_conn

        result = _check_sqlite()
        assert result["healthy"] is False
        assert "query exploded" in result["error"]
        mock_cursor.close.assert_called_once()
        mock_conn.close.assert_called_once()


class TestTerminalNotifyConsumerCheck:
    """#447: /health must detect unexpected terminal notification consumer exit."""

    def test_consumer_not_started_without_runtime(self):
        from video_transcript_api.api.routes.health import _check_terminal_notify_consumer

        with patch(
            "video_transcript_api.api.routes.health.get_runtime",
            side_effect=RuntimeError("no runtime"),
        ):
            result = _check_terminal_notify_consumer()

        assert result["healthy"] is True
        assert result["state"] == "not_started"

    def test_consumer_not_started_when_thread_is_none(self):
        from video_transcript_api.api.routes.health import _check_terminal_notify_consumer

        runtime = MagicMock()
        runtime.terminal_notify_thread = None
        with patch("video_transcript_api.api.routes.health.get_runtime", return_value=runtime):
            result = _check_terminal_notify_consumer()

        assert result["healthy"] is True
        assert result["state"] == "not_started"

    def test_consumer_running_is_healthy(self):
        import threading
        from video_transcript_api.api.routes.health import _check_terminal_notify_consumer

        thread = MagicMock()
        thread.is_alive.return_value = True
        runtime = MagicMock()
        runtime.terminal_notify_thread = thread
        runtime.terminal_notify_stop_event = threading.Event()
        with patch("video_transcript_api.api.routes.health.get_runtime", return_value=runtime):
            result = _check_terminal_notify_consumer()

        assert result["healthy"] is True
        assert result["state"] == "running"

    def test_consumer_exited_without_stop_event_is_unhealthy(self):
        import threading
        from video_transcript_api.api.routes.health import _check_terminal_notify_consumer

        thread = MagicMock()
        thread.is_alive.return_value = False
        thread.name = "terminal-notify-dispatcher"
        thread.ident = 12345
        runtime = MagicMock()
        runtime.terminal_notify_thread = thread
        runtime.terminal_notify_stop_event = threading.Event()
        mock_logger = MagicMock()

        with patch("video_transcript_api.api.routes.health.get_runtime", return_value=runtime), \
             patch("video_transcript_api.api.routes.health.logger", mock_logger):
            result = _check_terminal_notify_consumer()

        assert result["healthy"] is False
        assert result["state"] == "exited"
        assert result["error"] == "terminal_status_consumer_exited"
        mock_logger.error.assert_called_once()
        assert "terminal_status_consumer_exited" in mock_logger.error.call_args[0][0]

    def test_consumer_stopped_during_orderly_shutdown_is_healthy(self):
        import threading
        from video_transcript_api.api.routes.health import _check_terminal_notify_consumer

        thread = MagicMock()
        thread.is_alive.return_value = False
        stop_event = threading.Event()
        stop_event.set()
        runtime = MagicMock()
        runtime.terminal_notify_thread = thread
        runtime.terminal_notify_stop_event = stop_event

        with patch("video_transcript_api.api.routes.health.get_runtime", return_value=runtime):
            result = _check_terminal_notify_consumer()

        assert result["healthy"] is True
        assert result["state"] == "stopped"

    def test_dispatcher_logs_critical_if_preloop_setup_raises(self):
        from video_transcript_api.api.services import terminal_status

        mock_cm = MagicMock()
        mock_logger = MagicMock()
        with patch.object(terminal_status, "logger", mock_logger), \
             patch("video_transcript_api.api.context.get_cache_manager", return_value=mock_cm), \
             patch("video_transcript_api.api.context.get_runtime", side_effect=RuntimeError("runtime missing")):
            with pytest.raises(RuntimeError, match="runtime missing"):
                terminal_status.run_terminal_notification_dispatcher()

        mock_logger.critical.assert_called_once()
        mock_cm.close.assert_called_once()
