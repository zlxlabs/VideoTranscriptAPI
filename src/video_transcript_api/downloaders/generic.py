import os
from pathlib import Path
import mimetypes
import hashlib
import time
import requests
from urllib.parse import urlparse, unquote
from .base import BaseDownloader
from .models import VideoMetadata, DownloadInfo
from ..errors import InvalidURLError
from ..utils.logging import setup_logger
# 模块级导入（而非 from...import 具名导入）：保持 url_validator.validate_url_safe
# 可被测试通过 monkeypatch.setattr("...url_validator.validate_url_safe", ...) 打桩，
# 具名导入会在导入时绑定函数对象，使得对源模块属性的打桩失效。
from ..utils import url_validator
from ..utils.outbound_request_policy import (
    managed_request,
    OutboundRequestRejected,
    DownloadBudget,
    DownloadDeadlineExceeded,
    DownloadReadError,
    DownloadSizeLimitExceeded,
    download_to_path,
    media_download_headers,
)
import datetime

# 创建日志记录器
logger = setup_logger("generic_downloader")


class GenericDownloader(BaseDownloader):
    """
    通用下载器，用于处理直接的音视频下载链接
    """
    
    def __init__(self):
        """
        初始化通用下载器
        """
        super().__init__()
        self._cached_video_info: dict[str, dict] = {}
        # 支持的音视频扩展名
        self.supported_audio_extensions = {'.mp3', '.wav', '.m4a', '.aac', '.ogg', '.flac', '.wma'}
        self.supported_video_extensions = {'.mp4', '.avi', '.mkv', '.mov', '.wmv', '.flv', '.webm', '.m4v'}
        self.supported_extensions = self.supported_audio_extensions | self.supported_video_extensions

        # 初始化临时文件目录
        temp_dir_config = self.config.get("storage", {}).get("temp_dir", "./data/temp")
        self.temp_dir = os.path.abspath(temp_dir_config)
        # 确保临时目录存在
        os.makedirs(self.temp_dir, exist_ok=True)
        
    def can_handle(self, url):
        """
        判断是否可以处理该URL
        通用下载器作为兜底，可以处理任何URL

        参数:
            url: 视频URL

        返回:
            bool: 总是返回True作为兜底处理器
        """
        return True

    # 重定向最大跟随跳数：既要允许正常的 CDN/短链跳转，又要防止恶意或
    # 异常服务器无限重定向拖垮下载线程
    _MAX_REDIRECTS = 5

    def _validate_or_raise(self, url: str) -> None:
        """
        对 URL 做 SSRF 安全校验（协议白名单 + 私网/回环/链路本地/云元数据拦截 +
        DNS 二次解析校验），失败时转换为面向用户可读的 InvalidURLError。

        GenericDownloader 是兜底处理器（can_handle 恒为 True），任何未被其他
        平台专用下载器识别的 URL 都会落到这里，必须在发起任何网络请求前拦截。

        参数:
            url: 待校验的 URL

        抛出:
            InvalidURLError: URL 指向内网/回环/链路本地/云元数据等不安全地址，
                              或协议不在 http/https 白名单内
        """
        try:
            url_validator.validate_url_safe(url)
        except url_validator.URLValidationError as e:
            logger.error(f"URL 安全校验未通过，已阻止请求: {url}, 原因: {e}")
            raise InvalidURLError("URL 指向内部网络地址，已被安全策略拦截") from e

    def _safe_request(self, method: str, url: str, **kwargs) -> requests.Response:
        try:
            return managed_request(method, url, **kwargs)
        except OutboundRequestRejected as exc:
            raise InvalidURLError("URL rejected by outbound policy") from exc

    def _is_media_url(self, url):
        """
        检查URL是否直接指向媒体文件

        参数:
            url: 文件URL

        返回:
            bool: 是否是媒体文件URL

        抛出:
            InvalidURLError: HEAD 探测过程中命中不安全的重定向目标
        """
        try:
            parsed_url = urlparse(url)
            path = unquote(parsed_url.path.lower())

            # 检查URL路径中的文件扩展名
            _, ext = os.path.splitext(path)
            if ext in self.supported_extensions:
                return True

            # 尝试HEAD请求获取Content-Type（经 SSRF 校验 + 逐跳重定向校验）
            try:
                response = self._safe_request(
                    "head",
                    url,
                    timeout=10,
                    headers=media_download_headers(self.download_headers),
                )
                content_type = response.headers.get('Content-Type', '').lower()

                # 检查Content-Type是否是音视频类型
                if any(media_type in content_type for media_type in ['audio/', 'video/']):
                    return True
            except InvalidURLError:
                # SSRF 拦截需要向上抛出终止整个处理流程，不能当作"探测失败"忽略
                raise
            except requests.exceptions.RequestException:
                pass

            return False
        except InvalidURLError:
            raise
        except Exception as e:
            logger.error(f"检查媒体URL失败: {str(e)}")
            return False
    
    def get_video_info(self, url):
        """
        获取视频信息
        对于通用下载器，只返回基本信息
        
        参数:
            url: 视频URL
            
        返回:
            dict: 包含视频信息的字典

        抛出:
            InvalidURLError: URL 未通过 SSRF 安全校验
        """
        logger.info(f"通用下载器处理URL: {url}")

        # SSRF 校验：generic 下载器是兜底处理器，任何 URL 都可能落到这里，
        # 必须先过安全校验再发起任何网络请求（含下方的媒体类型 HEAD 探测）
        self._validate_or_raise(url)

        try:
            cache_id = self.extract_video_id(url)
            if cache_id in self._cached_video_info:
                logger.debug(f"[实例缓存命中] 使用缓存的视频信息: {cache_id}")
                return self._cached_video_info[cache_id]
        except Exception:
            cache_id = None
        
        # 检查是否是直接的媒体文件链接
        if self._is_media_url(url):
            logger.info(f"检测到直接媒体文件链接: {url}")
            
            # 从URL中尝试提取文件名
            parsed_url = urlparse(url)
            path = unquote(parsed_url.path)
            filename = os.path.basename(path)
            
            # 如果没有文件名或文件名不合法，生成一个
            if not filename or not any(filename.endswith(ext) for ext in self.supported_extensions):
                # 根据时间戳生成文件名
                timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
                # 尝试从HEAD请求获取文件类型（经 SSRF 校验 + 逐跳重定向校验）
                ext = '.mp4'  # 默认扩展名
                try:
                    response = self._safe_request(
                        'head',
                        url,
                        timeout=10,
                        headers=media_download_headers(self.download_headers),
                    )
                    content_type = response.headers.get('Content-Type', '').lower()
                    # 根据Content-Type确定扩展名
                    if 'audio/mpeg' in content_type or 'audio/mp3' in content_type:
                        ext = '.mp3'
                    elif 'audio/mp4' in content_type or 'audio/m4a' in content_type:
                        ext = '.m4a'
                    elif 'audio/' in content_type:
                        ext = '.mp3'  # 默认音频格式
                    elif 'video/' in content_type:
                        ext = '.mp4'  # 默认视频格式
                except InvalidURLError:
                    # SSRF 拦截需要向上抛出终止整个处理流程，不能静默回退默认扩展名
                    raise
                except requests.exceptions.RequestException:
                    pass
                filename = f"generic_{timestamp}{ext}"
            
            # 返回视频信息
            result = {
                "video_title": "",  # 留空，后续由LLM生成
                "author": "",
                "description": "",
                "download_url": url,
                "filename": filename,
                "platform": "generic",
                "video_id": self.extract_video_id(url),
                "is_generic": True  # 标记为通用下载
            }
            if cache_id:
                self._cached_video_info[cache_id] = result
            return result
        else:
            # 对于非直接媒体链接，尝试作为网页处理
            logger.warning(f"URL不是直接媒体文件链接，尝试作为网页处理: {url}")
            
            # 这里可以添加网页解析逻辑，尝试从网页中提取媒体链接
            # 目前暂时返回错误
            raise ValueError(f"无法处理该URL，不是有效的媒体文件链接: {url}")
    
    def get_subtitle(self, url):
        """
        获取字幕
        通用下载器不支持字幕
        
        参数:
            url: 视频URL
            
        返回:
            None
        """
        return None
    
    def extract_video_id(self, url):
        """
        提取视频ID
        对于通用URL，使用URL哈希作为ID
        
        参数:
            url: 视频URL
            
        返回:
            str: 视频ID
        """
        return hashlib.md5(url.encode()).hexdigest()[:16]
    
    def download_file(self, url, filename):
        """
        下载文件到本地，每次尝试都从头写入并校验完整性。

        参数:
            url: 文件URL
            filename: 本地文件名

        返回:
            str: 本地文件路径，如果下载失败则返回None

        抛出:
            InvalidURLError: URL 未通过 SSRF 安全校验（永久性错误，不重试）
        """
        # SSRF 校验：generic 下载器是兜底处理器，任何 URL 都可能落到这里，
        # 必须先过安全校验再发起任何网络请求
        self._validate_or_raise(url)

        # 落到当前任务的专属目录（data/temp/task_<id>/），实现：
        # 1) 任务结束时由 clean_up_task 一并 rmtree，不残留；
        # 2) 不同任务即使同名文件也写在各自目录，避免同名碰撞互相覆盖/误删。
        task_dir = self.temp_manager.get_current_task_dir()
        local_path = os.path.join(str(task_dir), filename)
        os.makedirs(os.path.dirname(local_path), exist_ok=True)

        max_retries = 3
        retry_backoff = (5, 15)
        # 整次下载（含下面的重试）共用同一个绝对截止（#443）
        budget = DownloadBudget()

        for attempt in range(max_retries):
            if attempt > 0:
                delay = min(
                    retry_backoff[min(attempt - 1, len(retry_backoff) - 1)],
                    max(budget.remaining(), 0.0),
                )
                logger.info(f"等待 {delay}s 后重试下载...")
                time.sleep(delay)
            temporary_path = None
            try:
                logger.info(f"开始下载文件 (尝试 {attempt + 1}/{max_retries}): {url}")
                # 响应生命周期、写前字节计数与绝对截止统一由受管出站入口负责；
                # 本类不再维护第二套落盘循环与大小判定。
                outcome = download_to_path(
                    url,
                    local_path,
                    budget=budget,
                    max_bytes=self.max_download_bytes,
                    source="generic",
                    headers=self.download_headers or None,
                )

                temporary_path = outcome.temporary_path
                if (
                    outcome.expected is not None
                    and outcome.written != outcome.expected
                ):
                    logger.warning(
                        f"文件大小不匹配: 期望 {outcome.expected}, 实际 {outcome.written}"
                    )
                    os.unlink(temporary_path)
                    continue

                if outcome.written == 0:
                    logger.warning("下载结果为空文件")
                    os.unlink(temporary_path)
                    continue

                if not self._validate_media_file(temporary_path):
                    logger.error(f"下载文件媒体校验失败: {local_path}")
                    os.unlink(temporary_path)
                    return None

                os.replace(temporary_path, local_path)
                temporary_path = None
                logger.info(
                    f"文件下载成功: {local_path} "
                    f"(大小: {outcome.written / (1024*1024):.2f} MB)"
                )
                return local_path

            except (DownloadSizeLimitExceeded, DownloadDeadlineExceeded):
                # 体积/时限是永久性终止条件；部分文件已由共享入口删除
                return None

            except (DownloadReadError, requests.exceptions.ReadTimeout) as e:
                # 流式读取中断不是永久错误：共享预算未耗尽时从头重发完整 GET，
                # 残留临时文件已由下载边界删除，校验通过后才原子替换目标文件（#601）
                cause = e.__cause__ or e
                logger.warning(
                    f"download-read-retry source=generic attempt={attempt + 1}/{max_retries} "
                    f"error={type(cause).__name__} reason={str(cause)[:200]} "
                    f"remaining_budget={max(budget.remaining(), 0.0):.1f}s"
                )

            except requests.exceptions.HTTPError as e:
                status = e.response.status_code if e.response is not None else None
                if status in (403, 404, 410):
                    # 确定的拒绝/不存在无需等待重试退避，快速失败
                    logger.error(f"HTTP {status}，不重试: {url}")
                    return None
                logger.warning(f"HTTP 错误 (尝试 {attempt + 1}/{max_retries}): {str(e)}")

            except url_validator.URLValidationError as e:
                # 受管出站入口对目的地/重定向的拒绝是永久性错误，重试无意义；
                # 本方法对外的既有契约仍是 InvalidURLError（用户可读的拒绝）。
                logger.error(f"下载中止：URL 未通过安全校验，已阻止请求: {url}, 原因: {e}")
                raise InvalidURLError("URL 指向内部网络地址，已被安全策略拦截") from e

            except InvalidURLError:
                # SSRF 拦截是永久性错误（重定向目标不安全），重试无意义，
                # 必须直接向上抛出终止整个下载，不能被当作瞬态故障重试或吞掉
                logger.error(f"下载中止：URL 未通过 SSRF 安全校验 (尝试 {attempt + 1}/{max_retries}): {url}")
                raise

            except requests.exceptions.ChunkedEncodingError as e:
                logger.warning(f"分块编码错误 (尝试 {attempt + 1}/{max_retries}): {str(e)}")

            except requests.exceptions.ConnectionError as e:
                logger.warning(f"连接错误 (尝试 {attempt + 1}/{max_retries}): {str(e)}")

            except requests.exceptions.Timeout as e:
                logger.warning(f"下载超时 (尝试 {attempt + 1}/{max_retries}): {str(e)}")

            except Exception as e:
                logger.error(f"下载异常 (尝试 {attempt + 1}/{max_retries}): {str(e)}")

            if temporary_path:
                Path(temporary_path).unlink(missing_ok=True)

            if budget.expired():
                logger.warning(
                    f"download-deadline-exceeded source=generic url={url[:100]} "
                    f"attempts={attempt + 1} budget={budget.seconds:.0f}s"
                )
                break

        logger.error(f"文件下载失败，已尝试 {max_retries} 次: {url}")
        return None

    def _fetch_metadata(self, url: str, video_id: str) -> VideoMetadata:
        info = self.get_video_info(url)
        return VideoMetadata(
            video_id=info.get("video_id", video_id),
            platform=info.get("platform", "generic"),
            title=info.get("video_title", ""),
            author=info.get("author", ""),
            description=info.get("description", ""),
            extra={"is_generic": True},
        )

    def _fetch_download_info(self, url: str, video_id: str) -> DownloadInfo:
        info = self.get_video_info(url)
        filename = info.get("filename")
        file_ext = None
        if filename and "." in filename:
            file_ext = filename.rsplit(".", 1)[-1]
        return DownloadInfo(
            download_url=info.get("download_url"),
            file_ext=file_ext,
            filename=filename,
        )
