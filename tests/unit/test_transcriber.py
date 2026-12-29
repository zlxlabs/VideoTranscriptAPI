"""
Transcriber unit tests.

Covers:
- Successful transcription flow
- Error handling when transcription fails
- File not found handling
- #430: the SDK and the ASR monitor consume the exact same endpoint URL
- #457: ``capswriter.enabled: false`` means the endpoint is never used

All console output must be in English only (no emoji, no Chinese).
"""

import ast
import os
import sys
from importlib.util import resolve_name
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from capswriter_asr import AsrError

from video_transcript_api.api.config_validation import validate_config
from video_transcript_api.errors import EmptyTranscriptError
from video_transcript_api.transcriber import Transcriber
from video_transcript_api.transcriber import capswriter_client as cc
from video_transcript_api.utils import asr_monitor as asr_monitor_module
from video_transcript_api.utils.asr_monitor import start_asr_monitor


def _startup_config(tmp_path, capswriter_section):
    """Minimal config accepted by the real startup entry (validate_config)."""
    return validate_config(
        {
            "api": {"host": "127.0.0.1", "port": 8000, "auth_token": "local-secret"},
            "concurrent": {"max_workers": 1, "queue_size": 2, "llm_max_workers": 1},
            "storage": {
                "cache_dir": str(tmp_path / "cache"),
                "workspace_dir": str(tmp_path / "workspace"),
                "temp_dir": str(tmp_path / "temp"),
            },
            "llm": {
                "api_key": "k",
                "base_url": "http://127.0.0.1:1/v1",
                "calibrate_model": "calibrate-model",
                "summary_model": "summary-model",
            },
            "capswriter": capswriter_section,
        }
    )


def test_sdk_and_monitor_use_the_same_canonical_endpoint(tmp_path, monkeypatch):
    """#430: one URL, parsed at startup, reaches both consumers unchanged.

    The port-less spelling is the regression under test: parsing it separately
    used to give the SDK port 6016 and the monitor port 80.
    """
    validated = _startup_config(tmp_path, {"server_url": "wss://asr.example"})
    sdk_urls = []

    def _sdk_stub(path, url, **kwargs):
        sdk_urls.append(url)
        raise AsrError("bad_request", "stop after the transport saw the URL", retryable=False)

    monkeypatch.setattr(cc, "transcribe_file_sync", _sdk_stub)
    audio = tmp_path / "sample.wav"
    audio.write_bytes(b"not really audio")

    transcriber = Transcriber(config=validated)
    with pytest.raises(RuntimeError):
        transcriber.transcribe(str(audio), output_base="sample")

    monkeypatch.setattr(asr_monitor_module.ASRMonitor, "start", lambda self: None)
    monitor = start_asr_monitor(validated)

    assert sdk_urls == ["wss://asr.example:6016"]
    assert monitor.services["CapsWriter"] == sdk_urls[0]


def test_disabled_capswriter_endpoint_is_never_used(tmp_path, monkeypatch):
    """#457: ``enabled: false`` is a real switch, not a credential-only flag:
    a disabled endpoint is never handed to the SDK."""
    sdk_calls = []
    monkeypatch.setattr(cc, "transcribe_file_sync", lambda *a, **k: sdk_calls.append(a))

    with pytest.raises(ValueError, match="asr-endpoint-disabled"):
        Transcriber(
            config={
                "capswriter": {"enabled": False, "server_url": "ws://asr.local"},
                "storage": {"workspace_dir": str(tmp_path)},
            }
        )

    assert sdk_calls == []


def test_transcriber_accepts_explicit_output_dir_and_preserves_workspace_default(
    tmp_path, monkeypatch
):
    """#423: explicit output_dir routes CapsWriter products there; default stays workspace."""
    workspace = tmp_path / "workspace"
    task_dir = tmp_path / "task_dir"
    monkeypatch.setattr(cc, "load_config", lambda: {"storage": {}, "capswriter": {}})
    monkeypatch.setattr(cc.Config, "generate_funasr_compat", True)

    from capswriter_asr import Transcript

    def _fake_sdk(file_path, *_args, **_kwargs):
        return Transcript(
            text="hello",
            tokens=["hello"],
            timestamps=[0.0],
            duration=1.0,
            raw={
                "text_accu": "hello",
                "tokens": ["hello"],
                "timestamps": [0.0],
                "task_id": "t-explicit-dir",
            },
        )

    monkeypatch.setattr(cc, "transcribe_file_sync", _fake_sdk)

    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"audio")
    cfg = {"capswriter": {"server_url": "ws://localhost:6006"}, "storage": {}}

    explicit = Transcriber(config=cfg, output_dir=task_dir)
    assert explicit.output_dir == str(task_dir)
    assert explicit.capswriter_client.output_dir == str(task_dir)
    explicit.transcribe(str(audio), output_base="task-explicit")
    assert (task_dir / "task-explicit.txt").is_file()
    assert (task_dir / "task-explicit_funasr.json").is_file()
    assert not workspace.exists() or list(workspace.iterdir()) == []

    cfg["storage"] = {"workspace_dir": str(workspace)}
    default_transcriber = Transcriber(config=cfg)
    assert default_transcriber.output_dir == str(workspace)
    assert default_transcriber.capswriter_client.output_dir == str(workspace)
    default_transcriber.transcribe(str(audio), output_base="task-default")
    assert (workspace / "task-default.txt").is_file()

    second_workspace = tmp_path / "second_workspace"
    second = Transcriber(config={**cfg, "storage": {"workspace_dir": str(second_workspace)}})
    second.transcribe(str(audio), output_base="second-default")
    assert (second_workspace / "second-default.txt").is_file()
    assert not (workspace / "second-default.txt").exists()


@pytest.mark.parametrize("storage", [None, {}, {"workspace_dir": None},
                                   {"workspace_dir": 123}, {"workspace_dir": " "}])
def test_invalid_default_workspace_fails_before_directory_creation(storage, monkeypatch):
    ensure_dir = MagicMock()
    monkeypatch.setattr("video_transcript_api.transcriber.transcriber.ensure_dir", ensure_dir)
    with pytest.raises(ValueError, match="workspace_dir"):
        Transcriber(config={"storage": storage})
    ensure_dir.assert_not_called()


def _api_import_violations(package_dir):
    violations = []
    for path in package_dir.rglob("*.py"):
        package = ".".join(("video_transcript_api", "transcriber", *path.relative_to(package_dir).parts[:-1]))
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        importlib_names = {"importlib"}
        import_module_names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                importlib_names.update(alias.asname or alias.name for alias in node.names if alias.name == "importlib")
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "importlib":
                import_module_names.update(alias.asname or alias.name for alias in node.names if alias.name == "import_module")
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                module = resolve_name("." * node.level + (node.module or ""), package)
                names = [module, *(f"{module}.{alias.name}" for alias in node.names)]
            elif isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str) and (
                isinstance(node.func, ast.Name) and node.func.id in {"__import__", *import_module_names}
                or isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
                and node.func.value.id in importlib_names and node.func.attr == "import_module"
            ):
                name = node.args[0].value
                if name.startswith("."):
                    package_arg = next((keyword.value for keyword in node.keywords if keyword.arg == "package"), None)
                    if package_arg is None and len(node.args) > 1:
                        package_arg = node.args[1]
                    if not isinstance(package_arg, ast.Constant) or not isinstance(package_arg.value, str) or not package_arg.value:
                        continue
                    if len(name) - len(name.lstrip(".")) > len(package_arg.value.split(".")):
                        continue
                    name = resolve_name(name, package_arg.value)
                names = [name]
            else:
                continue
            for name in names:
                parts = name.removeprefix("src.").split(".")
                if parts[:2] == ["video_transcript_api", "api"]:
                    violations.append(f"{path}:{node.lineno}: {name}")
    return violations


def test_transcriber_does_not_import_api():
    package_dir = Path(__file__).resolve().parents[2] / "src/video_transcript_api/transcriber"
    violations = _api_import_violations(package_dir)
    assert not violations, violations


@pytest.mark.parametrize("statement", [
    'importlib.import_module("video_transcript_api.api.config")',
    '__import__("video_transcript_api.api")',
    'from importlib import import_module; import_module("video_transcript_api.api.config")',
    'from importlib import import_module as im; im("video_transcript_api.api")',
    'import importlib as il; il.import_module("video_transcript_api.api.context")',
    'from importlib import import_module; import_module("..api.context", package="video_transcript_api.transcriber.transcriber")',
    'from importlib import import_module as im; im("..api.context", "video_transcript_api.transcriber.transcriber")',
    'import video_transcript_api.api',
    'from video_transcript_api import api',
])
def test_api_import_boundary_detects_imports(tmp_path, statement):
    (tmp_path / "example.py").write_text(statement, encoding="utf-8")
    assert len(_api_import_violations(tmp_path)) == 1


@pytest.mark.parametrize("statement", [
    'importlib.import_module("video_transcript_api.utils")',
    'from importlib import import_module; import_module("video_transcript_api.utils")',
    'import importlib as il; il.import_module(".utils", package="video_transcript_api")',
])
def test_api_import_boundary_allows_other_imports(tmp_path, statement):
    (tmp_path / "example.py").write_text(statement, encoding="utf-8")
    assert _api_import_violations(tmp_path) == []


class TestTranscriber(unittest.TestCase):
    """Test transcriber core flow."""

    def setUp(self):
        """Set up test environment."""
        self.temp_dir = tempfile.mkdtemp()
        self.test_config = {
            "capswriter": {
                "server_url": "ws://localhost:6006"
            },
            "storage": {
                "workspace_dir": self.temp_dir
            }
        }

        # Create a fake audio file
        self.test_audio_file = os.path.join(self.temp_dir, "test_audio.mp3")
        with open(self.test_audio_file, "w", encoding="utf-8") as f:
            f.write("fake audio")

    def tearDown(self):
        """Clean up test files."""
        import shutil
        if os.path.exists(self.temp_dir):
            shutil.rmtree(self.temp_dir)

    @patch("video_transcript_api.transcriber.transcriber.CapsWriterClient")
    def test_transcribe_success(self, mock_client_cls):
        """Successful transcription should return transcript text."""
        # Create a fake .txt output file
        txt_path = os.path.join(self.temp_dir, "test_output.txt")
        with open(txt_path, "w", encoding="utf-8") as f:
            f.write("This is the transcribed text.")

        # Mock client
        mock_client = MagicMock()
        mock_client.transcribe_file.return_value = (True, [Path(txt_path)])
        mock_client_cls.return_value = mock_client

        transcriber = Transcriber(config=self.test_config)
        result = transcriber.transcribe(self.test_audio_file, "test_output")

        mock_client.transcribe_file.assert_called_once_with(
            self.test_audio_file, output_base="test_output"
        )
        self.assertIn("transcript", result)
        self.assertEqual(result["transcript"], "This is the transcribed text.")

    @patch("video_transcript_api.transcriber.transcriber.logger")
    @patch("video_transcript_api.transcriber.transcriber.CapsWriterClient")
    def test_transcript_read_failure_raises_with_grep_marker(
        self, mock_client_cls, mock_logger
    ):
        """A transcript file read failure must not turn into an empty success."""
        txt_path = os.path.join(self.temp_dir, "unreadable.txt")
        with open(txt_path, "w", encoding="utf-8") as f:
            f.write("transcript")

        mock_client = MagicMock()
        mock_client.transcribe_file.return_value = (True, [Path(txt_path)])
        mock_client_cls.return_value = mock_client
        transcriber = Transcriber(config=self.test_config)

        with patch("builtins.open", side_effect=PermissionError("read denied")):
            with self.assertRaises(PermissionError):
                transcriber.transcribe(self.test_audio_file, "unreadable")

        self.assertTrue(
            any("TRANSCRIPT_READ_FAILED" in str(call) for call in mock_logger.error.call_args_list)
        )

    @patch("video_transcript_api.transcriber.transcriber.CapsWriterClient")
    def test_transcribe_whitespace_only_text_raises(self, mock_client_cls):
        """A successfully read but blank transcript must remain an error."""
        txt_path = os.path.join(self.temp_dir, "blank.txt")
        with open(txt_path, "w", encoding="utf-8") as f:
            f.write(" \n\t ")
        mock_client = MagicMock()
        mock_client.transcribe_file.return_value = (True, [Path(txt_path)])
        mock_client_cls.return_value = mock_client

        transcriber = Transcriber(config=self.test_config)

        with self.assertRaises(EmptyTranscriptError):
            transcriber.transcribe(self.test_audio_file, "blank")

    @patch("video_transcript_api.transcriber.transcriber.CapsWriterClient")
    def test_transcribe_failure(self, mock_client_cls):
        """Failed transcription should raise RuntimeError."""
        mock_client = MagicMock()
        mock_client.transcribe_file.return_value = (False, [])
        mock_client.last_failure_detail = ""
        mock_client_cls.return_value = mock_client

        transcriber = Transcriber(config=self.test_config)

        with self.assertRaises(RuntimeError):
            transcriber.transcribe(self.test_audio_file, "test_output")

    @patch("video_transcript_api.transcriber.transcriber.CapsWriterClient")
    def test_transcribe_file_not_found(self, mock_client_cls):
        """Non-existent audio file should raise FileNotFoundError."""
        mock_client_cls.return_value = MagicMock()

        transcriber = Transcriber(config=self.test_config)

        with self.assertRaises(FileNotFoundError):
            transcriber.transcribe("/nonexistent/audio.mp3", "test_output")


if __name__ == '__main__':
    unittest.main()
