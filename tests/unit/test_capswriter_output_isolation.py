"""#341 回归：CapsWriter 产物基名只由调用方任务级 output_base 决定。

旧实现按音频 stem（``file_path.with_suffix("").name``）在共享 output_dir 里
命名产物：两个音频 stem 相同、task_id 不同的任务先后完成时，后写者覆盖先写
者的正文 txt 与时间轴侧车 ``*_funasr.json``，两边都报成功。修复后写盘路径的
产物基名唯一来源是调用方传入的 output_base（含 task_id），缺失即抛
``CapsWriterContractError``（日志标记 ``CAPSWRITER-OUTPUT-BASE-REQUIRED``），
绝不回退到音频 stem。

前两个用例都经 ``Transcriber.transcribe`` 入口（与生产 save_cache 相同的链路），
断言读的是实际落盘字节——这些文件就是下游 save_cache 的输入。

All console output must be English only (no emoji, no Chinese).
"""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from capswriter_asr import Transcript

from video_transcript_api.transcriber import capswriter_client as cc
from video_transcript_api.transcriber import transcriber as transcriber_module
from video_transcript_api.transcriber.capswriter_client import (
    CapsWriterClient,
    CapsWriterContractError,
)

#: 写盘路径缺 output_base 的失败可见性标记（与 capswriter_client 源码一致）。
_OUTPUT_BASE_REQUIRED = "CAPSWRITER-OUTPUT-BASE-REQUIRED"


def _transcript(text: str, task_id: str) -> Transcript:
    tokens = list(text)
    return Transcript(
        text="echo-draft-must-not-leak-into-products",
        tokens=tokens,
        timestamps=[round(i * 0.1, 2) for i in range(len(tokens))],
        duration=1.0,
        raw={"text_accu": text, "task_id": task_id},
    )


@pytest.mark.parametrize(
    ("section", "host"), [({}, "localhost"), ({"server_url": "ws://asr.local"}, "asr.local")],
)
def test_capswriter_clients_default_to_health_port(tmp_path, monkeypatch, section, host):
    isolated_config = type("IsolatedConfig", (cc.Config,), {})
    monkeypatch.setattr(cc, "Config", isolated_config)
    monkeypatch.setattr(transcriber_module, "ClientConfig", isolated_config)
    monkeypatch.setattr(transcriber_module, "get_workspace_dir", lambda: str(tmp_path))
    config = {"capswriter": section}
    monkeypatch.setattr(cc, "load_config", lambda: config)

    CapsWriterClient(output_dir=str(tmp_path))
    assert (cc.Config.server_addr, cc.Config.server_port) == (host, 6016)
    transcriber_module.Transcriber(config=config)
    assert (cc.Config.server_addr, cc.Config.server_port) == (host, 6016)


def _make_transcriber(monkeypatch, output_dir: Path):
    monkeypatch.setattr(
        transcriber_module, "get_workspace_dir", lambda: str(output_dir)
    )
    monkeypatch.setattr(cc, "load_config", lambda: {"storage": {}, "capswriter": {}})
    monkeypatch.setattr(cc.Config, "generate_funasr_compat", True)
    return transcriber_module.Transcriber(
        config={"capswriter": {"server_url": "ws://localhost:6006"}, "storage": {}},
    )


def _run_two_tasks(monkeypatch, shared_dir, stem_a, stem_b, base_a, base_b):
    """与生产 save_cache 相同的上游链路：Transcriber.transcribe 两次调用。"""
    dir_a, dir_b = shared_dir.parent / "a", shared_dir.parent / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    audio_a, audio_b = dir_a / f"{stem_a}.mp4", dir_b / f"{stem_b}.mp4"
    audio_a.write_bytes(b"task-a audio")
    audio_b.write_bytes(b"task-b audio")

    text_a, text_b = "任务甲的正文。", "任务乙的正文。"
    txt_a = shared_dir / f"{base_a}.txt"
    sidecar_a = shared_dir / f"{base_a}_funasr.json"

    def _fake_sdk(file_path, *_args, **_kwargs):
        if Path(file_path) == audio_b:
            # 任务 B 在途时，任务 A 的产物必须已按 A 的 base 就位且完好。
            assert txt_a.read_bytes() == text_a.encode("utf-8")
            return _transcript(text_b, "task-b")
        return _transcript(text_a, "task-a")

    monkeypatch.setattr(cc, "transcribe_file_sync", _fake_sdk)
    transcriber = _make_transcriber(monkeypatch, shared_dir)

    result_a = transcriber.transcribe(str(audio_a), base_a)
    result_b = transcriber.transcribe(str(audio_b), base_b)

    # 读实际落盘字节（下游 save_cache 的输入就是这些文件）。
    assert txt_a.read_bytes() == text_a.encode("utf-8")
    txt_b = shared_dir / f"{base_b}.txt"
    assert txt_b.read_bytes() == text_b.encode("utf-8")

    data_a = json.loads(sidecar_a.read_text(encoding="utf-8"))
    data_b = json.loads(
        (shared_dir / f"{base_b}_funasr.json").read_text(encoding="utf-8")
    )
    assert data_a["task_id"] == "task-a"
    assert data_b["task_id"] == "task-b"
    assert "".join(s["text"] for s in data_a["segments"]) == text_a
    assert "".join(s["text"] for s in data_b["segments"]) == text_b

    assert result_a["txt_path"] == str(txt_a)
    assert result_b["txt_path"] == str(txt_b)
    assert result_a["transcript"] == text_a
    assert result_b["transcript"] == text_b


def test_same_stem_two_tasks_keep_their_own_products(tmp_path, monkeypatch):
    """同音频 stem、不同任务 base（共享 output_dir）：互不覆盖（D1 复现）。

    旧实现两个任务都写 stem 命名的同一组文件：先完成者的正文与时间轴被后
    完成者覆盖。本用例要求各任务产物按各自 base 落盘且字节各自正确——在旧
    实现上 base 命名的文件不存在，读盘即红。
    """
    _run_two_tasks(
        monkeypatch,
        tmp_path / "shared",
        stem_a="media",
        stem_b="media",
        base_a="261130-090000-taska",
        base_b="261130-090000-taskb",
    )


def test_distinct_stems_control_also_keys_products_by_base(tmp_path, monkeypatch):
    """对照组：不同 stem 的任务同样按各自 base 落盘，修复不得退化既有路径。

    旧实现按 stem 命名，base 命名的文件同样不存在，因此该用例在 base 上
    也红；修复后它证明改名没有破坏正常任务。
    """
    _run_two_tasks(
        monkeypatch,
        tmp_path / "shared",
        stem_a="media_a",
        stem_b="media_b",
        base_a="261130-090001-taska",
        base_b="261130-090001-taskb",
    )


def test_transcribe_file_without_output_base_fails_fast(tmp_path, monkeypatch):
    """直接调用写盘路径且不给 output_base：抛契约异常并记日志，磁盘零落盘。"""
    audio = tmp_path / "audio.mp4"
    audio.write_bytes(b"fixture")
    with patch.object(CapsWriterClient, "__init__", lambda self: None):
        client = CapsWriterClient()
    client.output_dir = str(tmp_path)
    client.log = MagicMock()

    def _sdk_must_not_run(*_args, **_kwargs):
        raise AssertionError("SDK must not be reached without output_base")

    monkeypatch.setattr(cc, "transcribe_file_sync", _sdk_must_not_run)

    with pytest.raises(CapsWriterContractError) as excinfo:
        client.transcribe_file(str(audio))

    assert _OUTPUT_BASE_REQUIRED in str(excinfo.value)
    logged = [call.args[0] for call in client.log.call_args_list if call.args]
    assert any(_OUTPUT_BASE_REQUIRED in line for line in logged)
    assert not list(tmp_path.glob("*.txt"))
    assert not list(tmp_path.glob("*_funasr.json"))
