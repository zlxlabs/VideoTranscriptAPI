"""Temporary file cleanup must not replace the server signal handlers."""


def test_cleanup_registration_does_not_install_signal_handlers(tmp_path, monkeypatch):
    import os
    import signal
    from video_transcript_api.utils.tempfile_manager import TempFileManager

    calls = []
    monkeypatch.setattr(os, "getpid", lambda: 123)
    monkeypatch.setattr(os, "getppid", lambda: 123)
    monkeypatch.setattr(signal, "signal", lambda *args: calls.append(args))
    manager = TempFileManager(str(tmp_path))
    assert calls == []
    manager.clean_up(silent=True)
