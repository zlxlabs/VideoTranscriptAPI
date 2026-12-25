import os
import re
import json
import math
import time
import uuid
import subprocess
import requests
from .base import BaseDownloader
from .bilibili_playurl import (
    AudioCandidatesExhausted,
    BilibiliPlayurlError,
    build_audio_plan,
    download_audio,
    fetch_playurl,
)
from .models import VideoMetadata, DownloadInfo
from ..utils.logging import setup_logger
from ..utils.outbound_request_policy import (
    DownloadBudget,
)

logger = setup_logger("bilibili_downloader")

# 官方 view API 的风控/瞬时错误码，遇到这些值时重试而非直接放弃
#   -412 请求被拦截（风控）  -799 请求过于频繁  -509 请求过于频繁(过载)
_RETRYABLE_CODES = {-412, -799, -509}
_OFFICIAL_API_MAX_RETRIES = 3      # 官方 API 最大尝试次数
_OFFICIAL_API_BACKOFF_BASE = 0.5   # 指数退避基数（秒）

_DURATION_TOLERANCE_CAP_SECONDS = 5.0
_DURATION_TOLERANCE_FLOOR_SECONDS = 2.0
_DURATION_TOLERANCE_RATIO = 0.02
_AUDIO_MEDIA_EXTENSIONS = {
    ".mp4", ".mp3", ".m4a", ".wav", ".webm", ".ogg", ".flv", ".avi", ".mkv",
}


def audio_duration_tolerance(expected_duration: float) -> float:
    """Hard-capped tolerance band around the expected duration."""
    return min(
        _DURATION_TOLERANCE_CAP_SECONDS,
        max(_DURATION_TOLERANCE_FLOOR_SECONDS, expected_duration * _DURATION_TOLERANCE_RATIO),
    )


def audio_duration_accepted(
    actual_duration: object, expected_duration: object
) -> bool:
    """Accept a physical audio duration against a strictly capped baseline."""
    if expected_duration is None:
        return True
    if (
        isinstance(expected_duration, bool)
        or not isinstance(expected_duration, (int, float))
    ):
        return True
    expected = float(expected_duration)
    if not math.isfinite(expected) or expected <= 0:
        return True
    if (
        isinstance(actual_duration, bool)
        or not isinstance(actual_duration, (int, float))
    ):
        return False
    actual = float(actual_duration)
    if not math.isfinite(actual) or actual <= 0:
        return False
    return abs(actual - expected) <= audio_duration_tolerance(expected)


def _coerce_duration(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number

def _generate_buvid3() -> str:
    """生成随机 buvid3 指纹 cookie。

    B 站对「完全无 cookie」的服务器 IP 风控最严，附带一个随机指纹即可显著降低
    被 -412/-799 拦截的概率，且无需真实账号、零维护（匿名下载也只需该指纹）。
    格式近似官方：<大写 UUID>infoc
    """
    return f"{str(uuid.uuid4()).upper()}infoc"


class BilibiliDownloader(BaseDownloader):
    """
    Bilibili视频下载器
    """
    def __init__(self):
        super().__init__()
        self._cached_video_info: dict[str, dict] = {}
        self._cached_metadata: dict[str, dict] = {}  # 缓存官方API的元数据
        # 实例级 buvid3 指纹，整个任务生命周期复用一个，避免每次请求都换指纹
        self._buvid3 = _generate_buvid3()
        self._subtitle_client = None

    def can_handle(self, url):
        """
        判断是否可以处理该URL

        参数:
            url: 视频URL

        返回:
            bool: 是否可以处理
        """
        return "bilibili.com" in url or "b23.tv" in url

    def _extract_video_id(self, url):
        """
        从URL中提取视频ID (BV号)

        参数:
            url: 视频URL

        返回:
            str: 视频身份；P1 保留 BV 号，后续分 P 使用 BV_pN
        返回的身份同时作为每分 P 的实例缓存键。
        纯函数、无 I/O：短链必须已由 URLParser 展开（issue #463）。
        """
        match = re.search(r"BV(\w+)", url)
        if match:
            bv_id = f"BV{match.group(1)}"
            page_num = self._extract_page_number(url)
            return f"{bv_id}_p{page_num}" if page_num > 1 else bv_id

        logger.error(f"无法从URL中提取Bilibili视频BV号: {url}")
        raise ValueError(f"无法从URL中提取Bilibili视频BV号: {url}")

    def _extract_page_number(self, url):
        """
        从URL中提取分P号

        参数:
            url: 视频URL，可能包含 ?p=X 或 &p=X 参数

        返回:
            int: 分P号，默认为1
        """
        # 匹配 ?p=X 或 &p=X
        match = re.search(r"[?&]p=(\d+)", url)
        if match:
            page_num = int(match.group(1))
            logger.info(f"从URL中提取到分P号: {page_num}")
            return page_num
        return 1

    def extract_video_id(self, url):
        """
        从URL中提取视频ID的公共方法

        参数:
            url: 视频URL
        返回:
            str: 视频ID
        """
        return self._extract_video_id(url)

    def _fetch_bilibili_official_metadata(self, bvid: str) -> dict:
        """
        调用Bilibili官方API获取视频元数据

        这个方法用于获取视频的完整元数据，包括标题、简介、作者等信息。
        API 无需登录即可访问公开视频的信息。

        参数:
            bvid: 视频的BV号（如 BV1zW2vB2Ey2）

        返回:
            dict: 包含以下字段的字典：
                - title (str): 视频标题
                - description (str): 视频简介
                - author (str): 作者昵称
                - author_id (int): 作者mid
                - duration (int): 视频时长（秒）
                - pubdate (int): 发布时间戳
            如果获取失败，返回空字典
        """
        # 检查实例级缓存
        if bvid in self._cached_metadata:
            logger.debug(f"[实例缓存命中] 使用缓存的B站官方元数据: {bvid}")
            return self._cached_metadata[bvid]

        api_url = f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}"

        # 构造请求头，模拟浏览器访问
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
            "Referer": f"https://www.bilibili.com/video/{bvid}",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }

        # Cookie 策略：优先使用配置的完整 cookie（高级用户/真实账号），
        # 否则附带一个随机 buvid3 指纹以躲避 IP 级风控（零维护）。
        configured_cookie = (
            self.config.get("bbdown", {}).get("bilibili_cookie", "") or ""
        ).strip()
        if configured_cookie:
            headers["Cookie"] = configured_cookie
            cookies = None
        else:
            cookies = {"buvid3": self._buvid3}

        # 重试循环：对超时/网络异常以及风控 code(-412/-799/-509) 做指数退避重试。
        # 注意 B 站风控是 HTTP 200 + body code 异常，状态码级重试无效，必须判 code。
        for attempt in range(1, _OFFICIAL_API_MAX_RETRIES + 1):
            try:
                logger.info(
                    f"调用B站官方API获取元数据: bvid={bvid} "
                    f"(尝试 {attempt}/{_OFFICIAL_API_MAX_RETRIES})"
                )
                response = requests.get(
                    api_url, headers=headers, cookies=cookies, timeout=5.0
                )
                response.raise_for_status()

                data = response.json()
                code = data.get("code")

                # 检查API返回状态
                if code != 0:
                    msg = data.get("message", "未知错误")
                    if code in _RETRYABLE_CODES and attempt < _OFFICIAL_API_MAX_RETRIES:
                        backoff = _OFFICIAL_API_BACKOFF_BASE * (2 ** (attempt - 1))
                        logger.warning(
                            f"B站官方API风控(code={code}, message={msg})，"
                            f"{backoff:.1f}s 后重试"
                        )
                        time.sleep(backoff)
                        continue
                    logger.warning(
                        f"B站官方API返回错误: code={code}, message={msg}"
                    )
                    return {}

                # 提取视频数据
                video_data = data.get("data", {})
                if not video_data:
                    logger.warning(f"B站官方API返回数据为空: bvid={bvid}")
                    return {}

                # 构造元数据字典
                metadata = {
                    "title": video_data.get("title", ""),
                    "description": video_data.get("desc", ""),
                    "author": video_data.get("owner", {}).get("name", ""),
                    "author_id": video_data.get("owner", {}).get("mid", ""),
                    "duration": video_data.get("duration", 0),
                    "aid": video_data.get("aid"),
                    "pages": video_data.get("pages", []),
                    "pubdate": video_data.get("pubdate", 0),
                }

                logger.info(
                    f"成功获取B站官方元数据: 标题='{metadata['title']}', "
                    f"作者='{metadata['author']}', "
                    f"简介长度={len(metadata['description'])} 字符"
                )

                # 缓存结果（实例级缓存）
                self._cached_metadata[bvid] = metadata

                return metadata

            except (requests.exceptions.Timeout, requests.exceptions.RequestException) as e:
                if attempt < _OFFICIAL_API_MAX_RETRIES:
                    backoff = _OFFICIAL_API_BACKOFF_BASE * (2 ** (attempt - 1))
                    logger.warning(
                        f"调用B站官方API异常({e})，{backoff:.1f}s 后重试"
                    )
                    time.sleep(backoff)
                    continue
                logger.warning(
                    f"调用B站官方API失败，已重试 {attempt} 次: {e}"
                )
                return {}
            except json.JSONDecodeError as e:
                logger.warning(f"解析B站官方API响应失败: {e}")
                return {}
            except Exception as e:
                logger.error(f"获取B站官方元数据时发生未知错误: {e}")
                return {}

        raise RuntimeError("Bilibili metadata retry loop ended without a result")

    def _select_download_page(self, metadata: dict, page_num: int):
        """Return ``(cid, page_duration)`` for the requested page, or ``None``."""
        pages = metadata.get("pages")
        if not isinstance(pages, list):
            return None
        page = next(
            (
                item for item in pages
                if isinstance(item, dict) and item.get("page") == page_num
            ),
            None,
        )
        if page is None:
            return None
        cid = page.get("cid")
        if not isinstance(cid, int) or isinstance(cid, bool) or cid <= 0:
            return None
        return cid, _coerce_duration(page.get("duration"))

    @staticmethod
    def _playurl_fallback_duration(data: dict):
        timelength = data.get("timelength")
        if isinstance(timelength, bool) or not isinstance(timelength, (int, float)):
            return None
        return _coerce_duration(float(timelength) / 1000.0)

    def _validate_media_file(self, file_path):
        """Validate media validity, require an audio stream and record its duration."""
        self.last_media_duration = None
        try:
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
                return False
            stdout_text = result.stdout.decode("utf-8", errors="replace")
            try:
                probe_data = json.loads(stdout_text)
            except json.JSONDecodeError as parse_error:
                logger.error(f"解析ffprobe输出失败: {parse_error}")
                return False
            streams = probe_data.get("streams") or []
            audio_streams = [
                stream for stream in streams
                if isinstance(stream, dict) and stream.get("codec_type") == "audio"
            ]
            if not audio_streams:
                logger.error(f"文件中没有找到音频流: {file_path}")
                return False
            duration = _coerce_duration(
                (probe_data.get("format") or {}).get("duration")
            )
            if duration is None:
                for stream in audio_streams:
                    duration = _coerce_duration(stream.get("duration"))
                    if duration is not None:
                        break
            if duration is not None:
                self.last_media_duration = duration
                if duration < 1.0:
                    logger.error(f"媒体文件时长过短: {duration}秒")
                    return False
            else:
                logger.warning(f"无法获取媒体文件时长: {file_path}")
            return True
        except subprocess.TimeoutExpired:
            logger.error(f"ffprobe超时: {file_path}")
            return False
        except FileNotFoundError:
            logger.warning("ffprobe未找到，跳过媒体文件验证")
            return (
                os.path.splitext(str(file_path))[1].lower() in _AUDIO_MEDIA_EXTENSIONS
            )
        except Exception as e:
            logger.error(f"验证媒体文件时出错: {e}")
            return False

    def _validate_audio_candidate(self, file_path, expected_duration) -> bool:
        """Single acceptance callback passed into the playurl candidate loop."""
        self.last_media_duration = None
        if not self._validate_media_file(file_path):
            self.last_media_duration = None
            return False
        actual_duration = self.last_media_duration
        if not audio_duration_accepted(actual_duration, expected_duration):
            logger.warning(
                "bilibili-playurl-failed stage=validation reason=duration_mismatch "
                f"expected={expected_duration} actual={actual_duration}"
            )
            self.last_media_duration = None
            return False
        return True

    def _get_video_info_playurl(self, url):
        """Download Bilibili audio via WBI playurl and bounded Range requests."""
        self.last_media_duration = None
        video_id = self._extract_video_id(url)
        bv_id = re.sub(r"_p\d+$", "", video_id)
        page_num = self._extract_page_number(url)
        logger.info(
            f"使用纯 Python WBI playurl 下载Bilibili音频: video_id={video_id}, page={page_num}"
        )
        metadata = self._fetch_bilibili_official_metadata(bv_id)
        selected = self._select_download_page(metadata, page_num)
        if selected is None:
            logger.warning(
                "bilibili-playurl-failed stage=metadata reason=page_missing "
                f"bvid={bv_id} page={page_num}"
            )
            raise BilibiliPlayurlError(
                "bilibili-playurl-failed: stage=metadata reason=page_missing"
            )
        cid, page_duration = selected
        aid = metadata.get("aid")
        if not isinstance(aid, int) or isinstance(aid, bool):
            aid = None
        budget = DownloadBudget()
        data = fetch_playurl(
            bvid=bv_id,
            cid=cid,
            buvid3=self._buvid3,
            budget=budget,
            aid=aid,
        )
        expected_duration = (
            page_duration
            if page_duration is not None
            else self._playurl_fallback_duration(data)
        )
        plan = build_audio_plan(data)
        target_path = str(self.temp_manager.create_temp_file(suffix=".m4a"))

        try:
            for attempt in (1, 2):
                try:
                    download_audio(
                        plan,
                        bvid=bv_id,
                        budget=budget,
                        max_bytes=self.max_download_bytes,
                        target_path=target_path,
                        validator=self._validate_audio_candidate,
                        expected_duration=expected_duration,
                    )
                    break
                except AudioCandidatesExhausted as exc:
                    if (
                        attempt == 1
                        and exc.refreshable
                        and not budget.expired()
                    ):
                        logger.warning(
                            "bilibili-playurl-failed stage=refresh "
                            f"reason=all_candidates_403 bvid={bv_id}"
                        )
                        data = fetch_playurl(
                            bvid=bv_id,
                            cid=cid,
                            buvid3=self._buvid3,
                            budget=budget,
                            aid=aid,
                        )
                        if expected_duration is None:
                            expected_duration = self._playurl_fallback_duration(data)
                        plan = build_audio_plan(data)
                        continue
                    raise
        except Exception:
            self.last_media_duration = None
            self._discard_temp(target_path)
            raise

        title = metadata.get("title") or f"bilibili_{bv_id}"
        author = metadata.get("author") or ""
        logger.info(
            f"成功使用 WBI playurl 下载Bilibili音频: ID={bv_id}, 标题={title}"
        )
        return {
            "video_id": video_id,
            "video_title": title,
            "author": author,
            "download_url": None,
            "filename": os.path.basename(target_path),
            "local_file": target_path,
            "platform": "bilibili",
            "downloaded": True,
        }

    def get_video_info(self, url):
        """
        获取视频信息并通过 WBI playurl 下载音频媒体

        参数:
            url: 视频URL

        返回:
            dict: 包含视频信息的字典
        """
        video_id = self._extract_video_id(url)
        if video_id in self._cached_video_info:
            logger.debug(f"[实例缓存命中] 使用缓存的视频信息: {video_id}")
            return self._cached_video_info[video_id]

        logger.info("使用 WBI playurl 下载Bilibili音频")
        result = self._get_video_info_playurl(url)

        self._cached_video_info[video_id] = result
        return result

    def download_file(self, url, filename):
        """
        下载文件到本地

        参数:
            url: 文件URL或本地文件路径
            filename: 本地文件名

        返回:
            str: 本地文件路径，如果下载失败则返回None
        """
        # 检查是否已经是本地文件
        if isinstance(url, str) and os.path.exists(url):
            logger.info(f"文件已存在于本地: {url}")
            return url

        # 调用父类方法下载文件
        return super().download_file(url, filename)

    def get_subtitle(self, url):
        """Backward-compatible text-only view of the WBI subtitle result."""
        result = self.get_subtitle_result(url)
        return result.text if result else None

    def get_subtitle_result(self, url: str):
        """Try the official WBI subtitle path; ``None`` selects audio + ASR."""
        bbdown_config = self.config.get("bbdown", {})
        if bbdown_config.get("subtitle_enabled", True) is False:
            return None
        if self._subtitle_client is None:
            # Lazy construction observes the effective instance config and avoids
            # any CookieCloud work during metadata probing or ASR-only routes.
            from .bilibili_subtitle import BilibiliSubtitleClient

            self._subtitle_client = BilibiliSubtitleClient(
                bbdown_config,
                self._fetch_bilibili_official_metadata,
                self._buvid3,
            )
        return self._subtitle_client.get_subtitle_result(url)

    def _fetch_metadata(self, url: str, video_id: str) -> VideoMetadata:
        """
        获取视频元数据

        以 B 站官方 API 为标题/作者/简介的唯一数据源（廉价、无下载）。

        关键设计（L1 解耦）：
            get_video_info() 会触发整段音频「下载」，绝不能放进元数据阶段——
            否则下载抖动/超时抛出的异常会连累已经成功拿到的官方元数据，导致
            标题/作者退化成短链码 / "Unknown"（历史 bug）。
            因此元数据阶段零下载，实际下载统一由 _fetch_download_info 负责。

        参数:
            url: 视频URL
            video_id: 视频ID（BV号或 BV_pN）

        返回:
            VideoMetadata: 标准化的视频元数据对象
        """
        official_metadata = self._fetch_bilibili_official_metadata(
            re.sub(r"_p\d+$", "", video_id)
        )

        # 官方 API 失败时回退到稳定 video_id（BV 号或 BV_pN），绝不触发下载或 TikHub 请求
        title = official_metadata.get("title") or video_id
        author = official_metadata.get("author") or ""
        description = official_metadata.get("description", "")
        duration = official_metadata.get("duration")
        pages = official_metadata.get("pages") or []
        page_num = self._extract_page_number(url)
        page = next(
            (item for item in pages if isinstance(item, dict) and item.get("page") == page_num),
            None,
        )
        if page is not None or page_num > 1:
            value = page.get("duration") if page is not None else None
            duration = (
                value if isinstance(value, (int, float)) and not isinstance(value, bool)
                and math.isfinite(value) and value > 0 else None
            )

        extra = {}
        if official_metadata.get("author_id"):
            extra["author_id"] = official_metadata.get("author_id")
        if official_metadata.get("pubdate"):
            extra["pubdate"] = official_metadata.get("pubdate")

        logger.info(
            f"获取元数据完成: 标题='{title[:30]}', "
            f"作者='{author}', "
            f"简介={'有' if description else '无'}, "
            f"来源={'官方API' if official_metadata.get('title') else '回退'}"
        )

        return VideoMetadata(
            video_id=video_id,
            platform="bilibili",
            title=title,
            author=author,
            description=description,
            duration=duration,
            extra=extra,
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
            local_file=info.get("local_file"),
            downloaded=bool(info.get("downloaded")),
        )
