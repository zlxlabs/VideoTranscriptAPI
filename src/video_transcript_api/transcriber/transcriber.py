import os
import re
import sys
import json
import shutil
import time
from pathlib import Path
from ..errors import EmptyTranscriptError
from ..utils.asr_monitor import (
    ASR_ENDPOINT_DISABLED,
    asr_endpoint_enabled,
    resolve_asr_endpoint,
    redact_asr_endpoint,
)
from ..utils.logging import setup_logger, load_config, ensure_dir
from .capswriter_client import CapsWriterClient, Config as ClientConfig

logger = setup_logger("transcriber")

_workspace_dir_cache = None


def get_workspace_dir():
    global _workspace_dir_cache
    if _workspace_dir_cache is None:
        from ..api.context import get_workspace_dir as _get_workspace_dir_impl

        _workspace_dir_cache = _get_workspace_dir_impl()
    return _workspace_dir_cache


class Transcriber:
    """
    音视频转录器，基于CapsWriter-Offline客户端
    """

    def __init__(self, config=None, output_dir=None):
        """Initialize transcriber with caller-supplied or default workspace directory."""
        if config is None:
            config = load_config()

        if output_dir is not None and not str(output_dir).strip():
            raise ValueError("output_dir must not be empty")

        self.config = config
        self.output_dir = (
            str(output_dir) if output_dir is not None else get_workspace_dir()
        )
        self.max_retries = config.get("capswriter", {}).get("max_retries", 3)
        self.retry_delay = config.get("capswriter", {}).get("retry_delay", 5)

        ensure_dir(self.output_dir)

        # 设置Client_Only配置
        self._setup_client_config()

    def _setup_client_config(self):
        """
        设置CapsWriter客户端的配置

        端点由 :func:`resolve_asr_endpoint` 唯一解析（issue #430）：这里不再按
        冒号切分、也不重拼 ``ws://``，SDK 拿到的就是监控会用的那个 URL。
        ``enabled: false`` 的段是真开关：不构造客户端、不连任何端点（issue #457）。
        """
        try:
            section = self.config.get("capswriter") or {}
            if not asr_endpoint_enabled(section):
                logger.warning(f"{ASR_ENDPOINT_DISABLED} section=capswriter client=skipped")
                raise ValueError(
                    f"{ASR_ENDPOINT_DISABLED}: capswriter.enabled is false, "
                    "the endpoint must not be used"
                )

            server_url = resolve_asr_endpoint("capswriter", section.get("server_url"))

            # 更新客户端配置
            ClientConfig.server_url = server_url

            # 设置输出格式 - 只生成txt文件
            ClientConfig.generate_txt = True  # 生成标准文本
            ClientConfig.generate_merge_txt = False
            ClientConfig.generate_json = False

            # 创建CapsWriter客户端实例
            self.capswriter_client = CapsWriterClient(
                server_url=server_url,
                output_dir=self.output_dir,
                max_retries=self.max_retries,
                retry_delay=self.retry_delay,
            )

            logger.info(f"已配置CapsWriter客户端，服务器: {redact_asr_endpoint(server_url)}")
        except Exception as e:
            logger.error(f"设置CapsWriter客户端配置失败: {type(e).__name__}")
            raise

    def transcribe(self, audio_path, output_base=None, media_duration=None):
        """
        转录音频文件

        参数:
            audio_path: 音频文件路径
            output_base: 产物文件基名（任务级身份，含 task_id，见
                transcription.py 的 temp_output_base）。None 时不做音频 stem
                兜底：由 capswriter_client.transcribe_file 以
                CAPSWRITER-OUTPUT-BASE-REQUIRED fail fast（#341）
            media_duration: 媒体时长（秒），由下载阶段的探测给出，仅用于算
                转录时限预算；为 None 时不传 deadline_total，保持 SDK
                自动预算（见 capswriter_client._transcription_deadline）

        返回:
            dict: 包含转录结果的字典
                - transcript: 纯文本转录结果
                - merge_txt_path: 合并文本文件路径
        """
        try:
            logger.info(f"开始转录音频文件: {audio_path}")

            # output_base 必须由调用方提供（#341：任务级身份，含 task_id），
            # 这里不做音频 stem 兜底——产物基名的唯一来源是调用方的任务级
            # base，缺失时由 capswriter_client.transcribe_file fail fast，
            # 否则同 stem 任务共享 output_dir 时会互相串写产物。

            # 确保音频文件存在
            if not os.path.exists(audio_path):
                raise FileNotFoundError(f"音频文件不存在: {audio_path}")

            # 使用CapsWriter客户端进行转录（客户端内部已有重试逻辑）
            logger.info(f"调用CapsWriter客户端转录文件: {audio_path}")
            # 未探测到时长时不往下游多传一个必然为 None 的实参：缺省与 None 对下游
            # 完全等价（都不传 deadline_total，见 capswriter_client
            # ._transcription_deadline），而既有单参调用形状有外部 mock 锁着。
            extra = {} if media_duration is None else {"media_duration": media_duration}
            success, generated_files = self.capswriter_client.transcribe_file(
                audio_path, output_base=output_base, **extra
            )

            if success and generated_files:
                logger.info(f"转录完成，生成文件: {[str(f) for f in generated_files]}")

                # 准备返回结果
                result = {
                    "transcript": "",
                    "txt_path": None,
                    "funasr_json_data": None,  # 用于存储 FunASR 兼容格式的 JSON 数据
                    "generated_files": generated_files,  # 返回生成的文件列表，供后续清理
                }

                # 处理生成的文件
                for file_path in generated_files:
                    # 将Path对象转换为字符串
                    file_path_str = str(file_path)

                    # 处理txt文件
                    if file_path_str.endswith(".txt") and not file_path_str.endswith(
                        ".merge.txt"
                    ):
                        result["txt_path"] = file_path_str

                        # 读取转录文本
                        try:
                            with open(file_path_str, "r", encoding="utf-8") as f:
                                result["transcript"] = f.read()
                            logger.info(f"已从文本文件提取转录文本")
                        except Exception as e:
                            logger.error(
                                f"TRANSCRIPT_READ_FAILED: {file_path_str}: {e}"
                            )
                            raise
                        else:
                            if not result["transcript"].strip():
                                raise EmptyTranscriptError()

                    # 处理 FunASR 兼容格式的 JSON 文件
                    elif file_path_str.endswith("_funasr.json"):
                        # 侧车是本次转读的必需产物：读取失败必须同样失败。
                        # 这里若降级为 warning，缓存会收到
                        # funasr_json_data=None 并照常处理，时间轴产物静默丢失。
                        with open(file_path_str, "r", encoding="utf-8") as f:
                            result["funasr_json_data"] = json.load(f)
                        logger.info(f"已读取 FunASR 兼容格式 JSON: {file_path_str}")

                # 确保找到了txt文件
                if not result["txt_path"]:
                    error_msg = f"未找到文本文件: {audio_path}"
                    logger.error(error_msg)
                    raise RuntimeError(error_msg)

                return result
            else:
                # 客户端已把失败细节（code= 与原因）记在 last_failure_detail；
                # 不带进异常消息时通知里只剩一个本地路径，用户与运维都看不出
                # 真因（生产 4.9 小时任务即如此，见 capswriter_client
                # .last_failure_detail）。
                error_msg = f"转录文件失败: {audio_path}"
                detail = self.capswriter_client.last_failure_detail
                if detail:
                    detail = re.sub(r"wss?://[^\s\'\"]+", lambda match: redact_asr_endpoint(match.group()), detail)
                    error_msg += f", {detail}"
                logger.error(error_msg)
                raise RuntimeError(error_msg)

        except Exception as e:
            logger.error(f"转录音频文件失败: {type(e).__name__}")
            raise
