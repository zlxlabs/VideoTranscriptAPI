"""音频探测、音轨准入与文本片段工具（自 ``transcription.py`` 拆出）。

职责边界：

* :func:`_ensure_audio_track` —— issue #159 的唯一共享音轨准入判定，以及它依赖
  的 ffprobe 输出解析（:func:`_bounded_stderr_head` / :func:`_probe_media_duration`）；
* :func:`_local_upload_write_admission` —— 本地上传原子写的临时目录峰值预留；
* :func:`_rebuild_text_from_segments` / :func:`_extract_speaker_labels` —— 字幕
  正文与说话人标签的纯计算兜底。

门面访问约定：``logger`` / ``get_runtime`` / ``get_temp_manager`` /
``get_config`` 都是 ``transcription`` 门面上被测试 monkeypatch 的属性，本模块
一律在**函数体内**通过 ``from . import transcription as _facade`` 动态读取，
既保证既有 patch 100% 生效，也避免模块顶层的循环导入。
"""

import os
from pathlib import Path
from typing import Callable, Optional

from ...errors import InvalidMediaError
from ...transcriber.capswriter_client import _finite_time_or_none

_AUDIO_ADMISSION_PROBE_TIMEOUT = 30
_AUDIO_ADMISSION_NO_TRACK_MSG = (
    "该媒体不含音轨，无法转录（no_audio_track）"
)
_AUDIO_ADMISSION_PROBE_FAILED_MSG = (
    "无法校验媒体音轨（检查失败 media_probe_failed），请重试或换源"
)


def _bounded_stderr_head(stderr_bytes: Optional[bytes]) -> str:
    """把 ffprobe stderr 压成一行可 grep 的 ASCII 摘要（不整段回显原始输出）。"""
    if not stderr_bytes:
        return ""
    first_line = stderr_bytes.decode("utf-8", errors="replace").strip().splitlines()
    head = first_line[0] if first_line else ""
    return head.encode("ascii", "backslashreplace").decode("ascii")[:160]


def _probe_media_duration(probe_data: dict) -> Optional[float]:
    """从**已解析的**准入探测结果里取容器时长（秒，float）。

    准入探测的 argv 本来就带 ``-show_format``（issue #159 引入时即如此），
    ``format.duration`` 早就在手边：把这份**已有**结果交出去，不新增任何
    ffprobe / subprocess 调用。generic 下载器与 recorder:// 路径从不走
    ``BaseDownloader._validate_media_file``，``last_media_duration`` 在那里
    恒为 None，只读它会让这些路径永远拿不到转录时限预算。

    判据复用 :func:`capswriter_client._finite_time_or_none`（负数 / 非有限 /
    非数字一律 None）。容器没给 ``format.duration``（部分流式容器如此）时
    诚实返回 None，由调用方回退既有来源——不填默认值、不猜。
    """
    format_info = probe_data.get("format")
    raw_duration = format_info.get("duration") if isinstance(format_info, dict) else None
    return _finite_time_or_none(raw_duration)


def _ensure_audio_track(local_file: str) -> Optional[float]:
    """音轨准入：确认媒体至少含一条 audio 流，否则终止任务（issue #159）。

    这是本仓 ASR 入口唯一的共享准入判定，无状态、不依赖 downloader 实例
    （「已有本地文件」分支下 ``actual_downloader`` 是 None）。只有成功确认
    ≥1 条 audio 流才返回；其余情形一律抛既有 ``InvalidMediaError``，且两种
    失败归因严格区分：

    * ``no_audio_track``：成功探测到 0 条 audio 流 —— 输入本身的问题；
    * ``media_probe_failed``：文件不存在 / ffprobe 缺失 / 超时 / 非零退出 /
      JSON 非法 / 缺 streams / streams 畸形 —— **检查**本身失败，不得谎称
      输入无音轨（否则用户会去换源，而真正需要重试的是服务侧检查）。

    strict 准入：探测失败不放行。放行等于把无法证伪的输入当合格输入，正是
    本 issue 要消灭的那类假成功。

    返回：放行时一并交出本次探测到的容器时长（秒），供 issue #155 的转录时限
    预算使用；容器未提供 ``format.duration`` 时为 ``None``。拒绝路径仍走异常，
    消息与判级一个字未改。
    """
    from . import transcription as _facade

    logger = _facade.logger

    import json
    import subprocess

    if not local_file or not os.path.isfile(local_file):
        logger.error(
            f"[audio_track_admission] reject file={local_file} "
            f"reason=media_probe_failed detail=file_not_found"
        )
        raise InvalidMediaError(_AUDIO_ADMISSION_PROBE_FAILED_MSG)

    cmd = [
        "ffprobe",
        "-v", "quiet",
        "-print_format", "json",
        "-show_format", "-show_streams",
        local_file,
    ]
    try:
        result = subprocess.run(
            cmd, capture_output=True, timeout=_AUDIO_ADMISSION_PROBE_TIMEOUT
        )
    except FileNotFoundError:
        logger.error(
            f"[audio_track_admission] reject file={local_file} "
            f"reason=media_probe_failed detail=ffprobe_binary_missing"
        )
        raise InvalidMediaError(_AUDIO_ADMISSION_PROBE_FAILED_MSG)
    except subprocess.TimeoutExpired:
        logger.error(
            f"[audio_track_admission] reject file={local_file} "
            f"reason=media_probe_failed "
            f"detail=ffprobe_timeout timeout_s={_AUDIO_ADMISSION_PROBE_TIMEOUT}"
        )
        raise InvalidMediaError(_AUDIO_ADMISSION_PROBE_FAILED_MSG)

    if result.returncode != 0:
        logger.error(
            f"[audio_track_admission] reject file={local_file} "
            f"reason=media_probe_failed returncode={result.returncode} "
            f"stderr_head={_bounded_stderr_head(result.stderr)!r}"
        )
        raise InvalidMediaError(_AUDIO_ADMISSION_PROBE_FAILED_MSG)

    try:
        probe_data = json.loads(result.stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as parse_exc:
        logger.error(
            f"[audio_track_admission] reject file={local_file} "
            f"reason=media_probe_failed detail=ffprobe_stdout_not_json "
            f"error={type(parse_exc).__name__}"
        )
        raise InvalidMediaError(_AUDIO_ADMISSION_PROBE_FAILED_MSG)

    # 结构校验：root 必须是对象、streams 必须是列表、stream 必须是对象。
    # 畸形结构不是「无音轨」，是检查失败。
    streams = probe_data.get("streams") if isinstance(probe_data, dict) else None
    if not isinstance(probe_data, dict) or not isinstance(streams, list) or any(
        not isinstance(stream, dict) for stream in streams
    ):
        logger.error(
            f"[audio_track_admission] reject file={local_file} "
            f"reason=media_probe_failed detail=ffprobe_streams_malformed"
        )
        raise InvalidMediaError(_AUDIO_ADMISSION_PROBE_FAILED_MSG)

    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    if not audio_streams:
        logger.error(
            f"[audio_track_admission] reject file={local_file} "
            f"reason=no_audio_track streams={len(streams)}"
        )
        raise InvalidMediaError(_AUDIO_ADMISSION_NO_TRACK_MSG)

    # 时长复用同一次探测的输出（argv 里本来就有 -show_format），不额外探测。
    media_duration = _probe_media_duration(probe_data)

    logger.info(
        f"[audio_track_admission] admit file={local_file} "
        f"audio_streams={len(audio_streams)} streams={len(streams)}"
    )
    return media_duration


def _local_upload_write_admission(
    task_id: str,
) -> Callable[[Path, int], bool]:
    """Reserve the real local-upload atomic-write peak before creating a tmp file.

    The upload route reserves the source bytes first. CapsWriter calls this
    single optional callback for every text or compatibility JSON product;
    the callback measures the task directory, adds the UTF-8 tmp copy, and
    updates the same RuntimeContext reservation. This keeps source bytes,
    already-written products, and replacement peaks in one source of truth.
    """
    from . import transcription as _facade

    runtime = _facade.get_runtime()
    temp_manager = _facade.get_temp_manager()
    task_dir = temp_manager.get_task_dir(task_id)
    if task_dir is None:
        raise RuntimeError(f"local upload task directory missing: {task_id}")
    resolved_task_dir = task_dir.resolve()
    limits = _facade.get_config().get("storage", {}).get("upload_limits", {})
    budget_bytes = int(float(limits["upload_temp_budget_mib"]) * 1024 * 1024)
    base_dir = str(temp_manager.base_dir)

    def admit(target: Path, content_bytes: int) -> bool:
        if not target.resolve().is_relative_to(resolved_task_dir):
            raise ValueError(f"local upload writer escaped task directory: {target}")
        current_bytes = sum(
            path.stat().st_size
            for path in resolved_task_dir.rglob("*")
            if path.is_file()
        )
        peak_bytes = current_bytes + content_bytes
        accepted = runtime.reserve_upload_temp(
            task_id, peak_bytes, budget_bytes, base_dir
        )
        if not accepted:
            _facade.logger.error(
                "UPLOAD_TEMP_BUDGET_REJECTED task_id={} peak_bytes={} budget_bytes={}",
                task_id,
                peak_bytes,
                budget_bytes,
            )
        return accepted

    return admit


def _rebuild_text_from_segments(segments) -> str:
    """空 text 兜底：从 segments 的 text 字段重建字幕正文。

    真实场景：纯数字字幕正文行（如 "2024"）会被 SRT 文本提取逻辑当作
    序号行整行跳过，而 segments 提取路径按"文本永不丢失"不变式保留了
    这些条目——最终 text 为空、segments 非空。此时用 segments 重建非空
    正文，避免把空正文写进缓存 / 交给 LLM 阶段。拼接分隔符与既有字幕
    文本提取保持一致（单空格 join，见 youtube_api_client.
    parse_srt_to_subtitle_result / youtube._build_subtitle_result_from_
    snippets）。segments 里没有可用文本时返回空串（诚实降级，不编造）。
    """
    return " ".join(
        seg["text"].strip()
        for seg in segments
        if isinstance(seg, dict)
        and isinstance(seg.get("text"), str)
        and seg["text"].strip()
    )


def _extract_speaker_labels(dialogs) -> list[str]:
    """Extract stable speaker labels without dropping numeric ID zero,
    skipping empty-text dialogs.

    委托给 SpeakerInferencer.extract_speaker_labels（本地 codex review
    第 7 轮 H7）：读侧（本函数，供分层缓存预检计算 input_fingerprint 用）
    与写侧（SpeakerAwareProcessor.process() 基于 _coerce_dialogs 结果推导
    speakers 列表）必须使用同一份说话人标签提取逻辑——否则同一份 dialogs
    在"某个说话人只在空文本 dialog 里出现"这种边界输入上，两侧算出的
    说话人集合会不一致，进而让 input_fingerprint 永久不同：预检误判为
    "从未处理过"，明明已经缓存的说话人映射每次都被当作缓存未命中重新
    触发一轮 LLM 推断，并用这轮结果覆写已经落盘的产物。局部 import
    沿用本函数原有的懒加载风格（与下方 process_transcription 内部对
    同一个类的局部 import 保持一致，避免为一次纯计算在模块导入期就拉起
    整条 llm.core 依赖链）。
    """
    from ...llm.core.speaker_inferencer import SpeakerInferencer
    return SpeakerInferencer.extract_speaker_labels(dialogs)
