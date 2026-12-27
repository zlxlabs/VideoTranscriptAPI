import os
import re
import json
import requests
import time
from abc import ABC, abstractmethod
from typing import Dict, Optional
from urllib.parse import urlparse, parse_qs
from .models import VideoMetadata, DownloadInfo
from .subtitle_types import SubtitleResult
from ..errors import (
    DownloadFailedError,
    DownloadTimeoutError,
    InvalidMediaError,
    NetworkError,
)
from ..utils.logging import setup_logger, load_config, ensure_dir
from ..utils.outbound_request_policy import (
    DownloadBudget,
    DownloadDeadlineExceeded,
    DownloadReadError,
    DownloadSizeLimitExceeded,
    OutboundRequestRejected,
    download_to_path,
    max_download_bytes_from_config,
)

logger = setup_logger("downloaders")


def get_temp_manager():
    """获取临时文件管理器单例（下沉到 utils 的全局共享实例）。"""
    from ..utils.tempfile_manager import get_shared_temp_manager

    return get_shared_temp_manager()


class BaseDownloader(ABC):
    """
    下载器基类，定义了下载器的通用接口和功能
    """

    def __init__(self):
        self.config = load_config()
        self.api_key = self.config.get("tikhub", {}).get("api_key")
        self.temp_manager = get_temp_manager()
        # 下载文件大小上限（MB），0 表示不限制；防止超长视频/直播回放填满磁盘
        self.max_download_bytes = max_download_bytes_from_config(self.config)
        # 下载请求附加 headers（子类可覆盖，如伪装浏览器 UA 绕过 CDN 对 bot 的 403）
        self.download_headers: Dict[str, str] = {}
        # 实例级缓存（任务生命周期内有效）
        self._metadata_cache: Dict[str, VideoMetadata] = {}
        self._download_info_cache: Dict[str, DownloadInfo] = {}
        # 最近一次 _validate_media_file 探测到的媒体时长（秒）。该函数本来就把
        # format.duration 解析出来了，但此前只用于打日志与「时长 < 1 秒」的拒绝
        # 判断；issue #155 要用同一个值算转录时限预算，为它再跑一次 ffprobe 属于
        # 重复探测，故就地记在实例上（探测失败或没跑到时为 None）。
        self.last_media_duration: Optional[float] = None

    @abstractmethod
    def can_handle(self, url):
        """
        判断是否可以处理该URL

        参数:
            url: 视频URL

        返回:
            bool: 是否可以处理
        """
        pass

    @abstractmethod
    def extract_video_id(self, url: str) -> str:
        """
        提取视频ID（轻量级操作）

        参数:
            url: 视频URL

        返回:
            str: 视频ID
        """
        pass

    def get_metadata(self, url: str) -> VideoMetadata:
        """
        获取视频元数据（可能触发API请求）

        参数:
            url: 视频URL

        返回:
            VideoMetadata: 标准化元数据
        """
        video_id = self.extract_video_id(url)
        if video_id in self._metadata_cache:
            logger.info(f"使用缓存元数据: {video_id}")
            return self._metadata_cache[video_id]

        metadata = self._fetch_metadata(url, video_id)
        self._metadata_cache[video_id] = metadata
        return metadata

    @abstractmethod
    def _fetch_metadata(self, url: str, video_id: str) -> VideoMetadata:
        """子类实现：实际获取元数据的逻辑"""
        pass

    def get_download_info(self, url: str) -> DownloadInfo:
        """
        获取下载信息（可能触发API请求）

        参数:
            url: 视频URL

        返回:
            DownloadInfo: 标准化下载信息
        """
        video_id = self.extract_video_id(url)
        if video_id in self._download_info_cache:
            logger.info(f"使用缓存下载信息: {video_id}")
            return self._download_info_cache[video_id]

        download_info = self._fetch_download_info(url, video_id)
        self._download_info_cache[video_id] = download_info
        return download_info

    @abstractmethod
    def _fetch_download_info(self, url: str, video_id: str) -> DownloadInfo:
        """子类实现：实际获取下载信息的逻辑"""
        pass

    def get_subtitle_result(self, url: str) -> Optional[SubtitleResult]:
        """Return a platform subtitle with optional timeline/source metadata.

        Downloaders without a subtitle fast path inherit this no-op implementation,
        allowing the transcription pipeline to use one polymorphic entry point.
        """
        return None

    @abstractmethod
    def get_subtitle(self, url):
        """
        获取字幕，如果有的话

        参数:
            url: 视频URL

        返回:
            str: 字幕文本，如果没有则返回None
        """
        pass

    def get_video_info(self, url: str) -> dict:
        """
        兼容旧接口的 video_info 结构

        参数:
            url: 视频URL

        返回:
            dict: 兼容旧结构的视频信息
        """
        metadata = self.get_metadata(url)
        download_info = self.get_download_info(url)
        return self._build_legacy_video_info(metadata, download_info)

    def _build_legacy_video_info(
        self, metadata: VideoMetadata, download_info: DownloadInfo
    ) -> dict:
        """将标准化结构转换为旧的 video_info 字典"""
        legacy = {
            "video_id": metadata.video_id,
            "video_title": metadata.title,
            "author": metadata.author,
            "description": metadata.description,
            "download_url": download_info.download_url,
            "filename": download_info.filename,
            "platform": metadata.platform,
        }

        if download_info.file_ext:
            legacy["file_ext"] = download_info.file_ext
        if download_info.subtitle_url:
            legacy["subtitle_url"] = download_info.subtitle_url
        if download_info.local_file:
            legacy["local_file"] = download_info.local_file
        if download_info.downloaded:
            legacy["downloaded"] = True

        # 合并额外字段（避免覆盖标准键）
        for key, value in (metadata.extra or {}).items():
            if key not in legacy:
                legacy[key] = value
        for key, value in (download_info.extra or {}).items():
            if key not in legacy:
                legacy[key] = value

        return legacy

    def download_file(self, url, filename, max_retries: int = 3):
        """Download file to local temp directory with retry logic.

        Args:
            url: File download URL
            filename: Target filename (used for extension detection)
            max_retries: Maximum retry attempts for retryable errors

        Returns:
            str: Local file path on success, None on failure
        """
        # 每次下载开始时先清零：声明当前任务尚未拿到有效时长信息（issue #155）
        self.last_media_duration = None
        last_error = None
        # 整次下载（含下面已有的重试与退避）共用同一个绝对截止（#443）
        budget = DownloadBudget()

        for attempt in range(1, max_retries + 1):
            local_path = None
            temporary_path = None
            try:
                logger.info(f"downloading file (attempt {attempt}/{max_retries}): {url[:100]}...")

                ext = os.path.splitext(filename)[1] if "." in filename else ".tmp"
                local_path = self.temp_manager.create_temp_file(suffix=ext)

                # 响应生命周期、写前字节计数与绝对截止统一在受管出站入口里
                outcome = download_to_path(
                    url,
                    local_path,
                    budget=budget,
                    max_bytes=self.max_download_bytes,
                    headers=self.download_headers or None,
                    source="base",
                )
                temporary_path = outcome.temporary_path
                logger.info(f"actual file size: {outcome.written / 1024 / 1024:.2f} MB")

                if outcome.expected is not None and outcome.written != outcome.expected:
                    message = (
                        f"DOWNLOAD_LENGTH_MISMATCH: expected {outcome.expected}, "
                        f"actual {outcome.written}"
                    )
                    logger.error(message)
                    os.unlink(temporary_path)
                    raise DownloadFailedError(message)

                if outcome.written == 0:
                    os.unlink(temporary_path)
                    raise DownloadFailedError(f"downloaded file is 0 bytes: {local_path}")

                if not self._validate_media_file(temporary_path):
                    os.unlink(temporary_path)
                    raise InvalidMediaError(f"downloaded file is not valid media: {local_path}")

                os.replace(temporary_path, local_path)
                temporary_path = None
                logger.info(f"file downloaded and validated: {local_path}")
                return str(local_path)

            except (DownloadSizeLimitExceeded, DownloadDeadlineExceeded):
                # 体积/时限是永久性终止条件：部分文件已由共享入口删除，不再重试
                if temporary_path and os.path.exists(temporary_path):
                    os.unlink(temporary_path)
                return None

            except (DownloadReadError, requests.exceptions.ReadTimeout) as e:
                # 流式读取中断不是永久错误：共享预算未耗尽时从头重发完整 GET，
                # 残留临时文件已由下载边界删除，校验通过后才原子替换目标文件（#601）
                if temporary_path and os.path.exists(temporary_path):
                    os.unlink(temporary_path)
                    temporary_path = None
                cause = e.__cause__ or e
                logger.warning(
                    f"download-read-retry source=base attempt={attempt}/{max_retries} "
                    f"error={type(cause).__name__} reason={str(cause)[:200]} "
                    f"remaining_budget={max(budget.remaining(), 0.0):.1f}s"
                )
                last_error = DownloadFailedError(
                    f"read interrupted: {type(cause).__name__}: {cause}"
                )

            except OutboundRequestRejected as e:
                # 目的地被受管出站策略拒绝是永久性错误，重试无意义
                if temporary_path and os.path.exists(temporary_path):
                    os.unlink(temporary_path)
                logger.error(f"download rejected by outbound policy, not retrying: {e}")
                return None

            except InvalidMediaError:
                # Invalid media is not retryable
                logger.error(f"invalid media file, not retrying: {url}")
                return None

            except requests.exceptions.HTTPError as e:
                status = e.response.status_code if e.response is not None else None
                if status == 403:
                    logger.error(f"HTTP 403 Forbidden, not retrying: {url}")
                    return None
                last_error = NetworkError(f"HTTP {status}: {e}")

            except requests.exceptions.Timeout as e:
                last_error = DownloadTimeoutError(f"download timed out: {e}")

            except requests.exceptions.ConnectionError as e:
                last_error = NetworkError(f"connection error: {e}")

            except DownloadFailedError as e:
                last_error = e

            except Exception as e:
                last_error = DownloadFailedError(f"unexpected error: {e}")

            # Clean up on retry — only this download's file, never other tasks'
            if temporary_path and os.path.exists(temporary_path):
                os.unlink(temporary_path)

            if budget.expired():
                logger.warning(
                    f"download-deadline-exceeded source=base url={url[:100]} "
                    f"attempts={attempt} budget={budget.seconds:.0f}s"
                )
                return None

            if attempt < max_retries:
                wait = min(2 ** (attempt - 1), max(budget.remaining(), 0.0))
                logger.warning(
                    f"download attempt {attempt} failed: {last_error}, retrying in {wait}s"
                )
                time.sleep(wait)

        logger.error(f"download failed after {max_retries} attempts: {url}, error: {last_error}")
        return None

    def _discard_temp(self, path) -> None:
        """删除单个下载失败的临时文件并取消跟踪。

        只针对本次下载的文件，绝不调用全局 clean_up()，避免误删其他并发任务
        正在使用的在途文件（修复历史并发误删 bug）。
        """
        try:
            from pathlib import Path

            p = Path(path)
            if p.exists():
                p.unlink()
            self.temp_manager.untrack_file(p)
        except Exception as e:
            logger.warning(f"discard temp file failed: {path}, error: {e}")

    def _validate_media_file(self, file_path):
        """
        验证文件是否为有效的音视频文件

        参数:
            file_path: 文件路径

        返回:
            bool: 是否为有效的音视频文件。探测成功时写入 ``self.last_media_duration``。
        """
        # 每次探测前先清零：上一次文件的时长绝不能泄漏到这一次（重试会连续
        # 调用本函数，中间隔着一次完整的下载）。
        self.last_media_duration = None
        try:
            import subprocess

            # 使用ffprobe检查文件
            cmd = [
                "ffprobe",
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(file_path),
            ]

            result = subprocess.run(cmd, capture_output=True, text=False, timeout=30)

            if result.returncode != 0:
                logger.error(f"ffprobe检查文件失败: {file_path}")
                # 尝试解码错误输出
                try:
                    stderr_text = result.stderr.decode("utf-8")
                except UnicodeDecodeError:
                    try:
                        stderr_text = result.stderr.decode("gbk")
                    except UnicodeDecodeError:
                        stderr_text = result.stderr.decode("utf-8", errors="ignore")
                logger.error(f"ffprobe错误输出: {stderr_text}")
                return False

            # 解析ffprobe输出
            try:
                import json as json_module

                # 尝试解码标准输出
                try:
                    stdout_text = result.stdout.decode("utf-8")
                except UnicodeDecodeError:
                    try:
                        stdout_text = result.stdout.decode("gbk")
                    except UnicodeDecodeError:
                        stdout_text = result.stdout.decode("utf-8", errors="ignore")

                probe_data = json_module.loads(stdout_text)

                # 检查是否有音频或视频流
                streams = probe_data.get("streams", [])
                has_audio = any(
                    stream.get("codec_type") == "audio" for stream in streams
                )
                has_video = any(
                    stream.get("codec_type") == "video" for stream in streams
                )

                if not has_audio and not has_video:
                    logger.error(f"文件中没有找到音频或视频流: {file_path}")
                    return False

                # 获取文件时长
                format_info = probe_data.get("format", {})
                duration = format_info.get("duration")
                if duration:
                    duration_float = float(duration)
                    logger.info(f"媒体文件时长: {duration_float:.2f}秒")
                    # 时长已在此处解析出来，顺手留给转录时限预算用（issue #155），不新增探测
                    # 调用。赋值点在拒绝判定之前：被判过短的文件会带着这个值返回
                    # False，调用方此时根本不会走到转录。
                    self.last_media_duration = duration_float

                    # 检查时长是否合理（至少1秒）
                    if duration_float < 1.0:
                        logger.error(f"媒体文件时长过短: {duration_float}秒")
                        return False
                else:
                    logger.warning(f"无法获取媒体文件时长: {file_path}")

                logger.info(f"文件验证通过: 音频流={has_audio}, 视频流={has_video}")
                return True

            except Exception as parse_error:
                logger.error(f"解析ffprobe输出失败: {parse_error}")
                return False

        except subprocess.TimeoutExpired:
            logger.error(f"ffprobe超时: {file_path}")
            return False
        except FileNotFoundError:
            logger.warning("ffprobe未找到，跳过媒体文件验证")
            # 如果ffprobe不可用，至少检查文件扩展名
            valid_extensions = {
                ".mp4",
                ".mp3",
                ".m4a",
                ".wav",
                ".webm",
                ".ogg",
                ".flv",
                ".avi",
                ".mkv",
            }
            file_ext = os.path.splitext(file_path)[1].lower()
            return file_ext in valid_extensions
        except Exception as e:
            logger.error(f"验证媒体文件时出错: {e}")
            return False

    def make_api_request(self, endpoint, params=None):
        """
        调用TikHub API

        参数:
            endpoint: API端点
            params: 请求参数

        返回:
            dict: API响应
        """
        if not self.api_key:
            logger.error("TikHub API密钥未配置")
            raise ValueError("TikHub API密钥未配置")

        # 从配置中获取重试参数
        tikhub_config = self.config.get("tikhub", {})
        max_retries = tikhub_config.get("max_retries", 3)
        retry_delay = tikhub_config.get("retry_delay", 2)
        timeout = tikhub_config.get("timeout", 30)

        # 首先尝试主API密钥
        api_key = self.api_key

        # 确保API密钥不包含额外的空格和换行符
        api_key = api_key.strip()

        headers = {"Accept": "application/json", "Authorization": f"Bearer {api_key}"}

        url = f"https://api.tikhub.io{endpoint}"
        logger.info(f"发起API请求: {url}, 参数: {params}")
        logger.debug(
            f"API请求头: Accept: application/json, Authorization: Bearer {api_key[:5]}...{api_key[-5:]}"
        )

        last_error = None

        # 尝试使用主API密钥
        response = self._try_api_request(
            url, headers, params, max_retries, retry_delay, timeout
        )
        if response:
            return response

        # 如果主API密钥失败，尝试备用API密钥
        alternate_api_key = tikhub_config.get("alternate_api_key")
        if alternate_api_key and alternate_api_key != "请替换为您的实际API密钥":
            # 确保备用API密钥不包含额外的空格和换行符
            alternate_api_key = alternate_api_key.strip()

            logger.info("主API密钥请求失败，尝试使用备用API密钥")
            headers["Authorization"] = f"Bearer {alternate_api_key}"
            logger.debug(
                f"备用API请求头: Accept: application/json, Authorization: Bearer {alternate_api_key[:5]}...{alternate_api_key[-5:]}"
            )

            response = self._try_api_request(
                url, headers, params, max_retries, retry_delay, timeout
            )
            if response:
                return response

        # 如果所有尝试都失败
        error_message = "所有API请求尝试均失败"
        if last_error:
            error_message += f": {str(last_error)}"
        logger.error(error_message)
        raise ValueError(error_message)

    def _try_api_request(self, url, headers, params, max_retries, retry_delay, timeout):
        """
        尝试API请求，包含重试逻辑

        参数:
            url: API URL
            headers: 请求头
            params: 请求参数
            max_retries: 最大重试次数
            retry_delay: 重试间隔(秒)
            timeout: 请求超时(秒)

        返回:
            dict: 成功时返回API响应，失败时返回None
        """
        last_error = None

        for attempt in range(1, max_retries + 1):
            try:
                logger.info(f"API请求尝试 {attempt}/{max_retries}")

                # 记录完整请求信息（不包含敏感信息）
                logger.debug(f"请求URL: {url}")
                logger.debug(f"请求参数: {params}")
                logger.debug(
                    f"请求头: {', '.join([f'{k}: {v[:15]}...' if k == 'Authorization' else f'{k}: {v}' for k, v in headers.items()])}"
                )

                response = requests.get(
                    url, headers=headers, params=params, timeout=timeout
                )

                # 记录HTTP状态码和响应头
                logger.info(f"API响应状态码: {response.status_code}")
                logger.debug(f"响应头: {dict(response.headers)}")

                # 保存前1000个字符的响应内容（仅调试模式）
                response_preview = (
                    response.text[:1000] if len(response.text) > 1000 else response.text
                )
                logger.debug(f"响应内容预览: {response_preview}")

                # 检查是否返回错误状态码
                if response.status_code != 200:
                    error_message = f"API请求失败，状态码: {response.status_code}"
                    try:
                        error_data = response.json()
                        error_message += (
                            f", 错误信息: {error_data.get('message', '未知错误')}"
                        )
                        logger.debug(f"错误响应JSON: {error_data}")
                    except Exception as json_error:
                        error_message += f", 响应内容: {response.text[:100]}"
                        logger.debug(f"解析错误响应失败: {str(json_error)}")

                    logger.error(error_message)

                    # 如果是授权问题，直接失败不再重试
                    if response.status_code in (401, 403):
                        last_error = ValueError(f"API授权失败: {error_message}")
                        break

                    # 404 表示端点不存在，跳过重试
                    if response.status_code == 404:
                        logger.warning(
                            f"API endpoint not found (404), skipping retry: {url}"
                        )
                        last_error = ValueError(error_message)
                        break

                    # 如果是服务器错误，尝试重试
                    if response.status_code >= 500 and attempt < max_retries:
                        logger.warning(f"服务器错误，{retry_delay}秒后重试...")
                        time.sleep(retry_delay)
                        continue

                    # 对于400错误，如果可能是URL编码问题，尝试不同的编码方式
                    if response.status_code == 400 and attempt < max_retries:
                        logger.warning(
                            f"400错误，可能是参数编码问题，尝试不同的请求方式"
                        )
                        try:
                            # 构建完整URL，包含参数
                            param_str = "&".join(
                                [f"{k}={v}" for k, v in params.items()]
                            )
                            full_url = f"{url}?{param_str}"
                            logger.debug(f"尝试直接请求完整URL: {full_url}")

                            # 直接请求完整URL
                            response = requests.get(
                                full_url, headers=headers, timeout=timeout
                            )

                            if response.status_code == 200:
                                logger.info("使用完整URL成功获取响应")
                                try:
                                    result = response.json()
                                    return result
                                except json.JSONDecodeError:
                                    logger.error("解析JSON响应失败")
                        except Exception as retry_error:
                            logger.warning(f"重试请求失败: {str(retry_error)}")

                        # 继续常规重试
                        time.sleep(retry_delay)
                        continue

                    last_error = ValueError(error_message)
                    break

                # 尝试解析JSON响应
                try:
                    result = response.json()

                    # 确保响应是字典类型
                    if not isinstance(result, dict):
                        logger.error(f"API响应格式错误，预期字典，实际: {type(result)}")
                        last_error = ValueError("API响应格式错误，无法解析响应")
                        break

                    # 检查响应中的code字段
                    if "code" in result and result["code"] != 200:
                        logger.warning(
                            f"API返回非成功状态码: {result.get('code')}, 消息: {result.get('message', '无消息')}"
                        )

                    return result
                except json.JSONDecodeError as e:
                    logger.error(
                        f"解析API响应JSON失败: {str(e)}, 响应内容: {response.text[:100]}"
                    )
                    last_error = ValueError(f"无法解析API响应: {str(e)}")
                    break

            except requests.RequestException as e:
                last_error = e
                logger.warning(f"API请求异常: {str(e)}, {type(e).__name__}")

                if attempt < max_retries:
                    logger.warning(f"API请求失败: {str(e)}, {retry_delay}秒后重试...")
                    time.sleep(retry_delay)
                else:
                    logger.error(f"API请求失败，已达到最大重试次数: {str(e)}")

        # 所有尝试都失败
        if last_error:
            logger.error(f"API请求失败: {str(last_error)}")
        return None
