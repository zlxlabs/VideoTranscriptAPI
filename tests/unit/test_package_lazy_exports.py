"""Contracts for the top-level lazy package exports."""
import os
from pathlib import Path
import subprocess
import sys

import pytest


def test_cold_notification_import_does_not_load_api():
    code = """
import sys
import video_transcript_api
assert {'app', 'setup_logger'} <= set(dir(video_transcript_api))
import video_transcript_api.utils.notifications
assert 'video_transcript_api.api.server' not in sys.modules
assert 'uvicorn' not in sys.modules
"""
    root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        filter(None, (str(root / "src"), env.get("PYTHONPATH")))
    )
    env["VTAPI_CONFIG"] = str(root / "config" / "config.example.jsonc")
    subprocess.run([sys.executable, "-c", code], check=True, env=env)


def test_exports_are_real_objects_and_unknown_attribute_fails():
    import video_transcript_api
    from video_transcript_api import app, setup_logger
    from video_transcript_api.api.server import app as real_app
    from video_transcript_api.utils.logging import setup_logger as real_setup_logger

    assert {'app', 'setup_logger'} <= set(dir(video_transcript_api))
    assert app is real_app
    assert setup_logger is real_setup_logger
    with pytest.raises(AttributeError, match="has no attribute"):
        video_transcript_api.not_an_export
