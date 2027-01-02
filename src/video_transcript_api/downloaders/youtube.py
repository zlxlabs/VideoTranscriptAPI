import os
import html
import re
import json
import math
import time
import datetime
import xml.etree.ElementTree as ET
import requests
import shutil
import yt_dlp
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from youtube_transcript_api import YouTubeTranscriptApi
from youtube_transcript_api._errors import TranscriptsDisabled, VideoUnavailable, IpBlocked
from .base import BaseDownloader
from .models import VideoMetadata, DownloadInfo
from .subtitle_types import SubtitleResult, sanitize_time_pair
from .youtube_subtitle_policy import SubtitleTrack, choose_subtitle, is_translated_track, language_family
from ..utils.logging import setup_logger
from ..utils import create_debug_dir
from ..utils.outbound_request_policy import (
    DownloadSizeLimitExceeded,
    check_written_bytes,
)
from ..utils.ytdlp import YtdlpConfigBuilder

# 创建日志记录器
logger = setup_logger("youtube_downloader")

# YouTube 视频 ID 只接受 11 位字母、数字、下划线、连字符，全匹配。
_YOUTUBE_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def _single_path_segment(remainder: str):
    """URL 路径里 ID 的严格取值：只允许一个空的尾部段（结尾斜杠）。

    ID 之后跟任何其它路径段或字符都必须原样返回给全匹配判非法，绝不在这里
    截断成一个合法 ID——否则 ``/shorts/<id>/../../x`` 会被清洗成 ``<id>``，
    受理的目标地址与提取出的 ID 就不一致了。
    """
    if remainder.endswith("/"):
        remainder = remainder[:-1]
    return remainder or None

def _tikhub_original_audio(items, audio_language):
    """Return the original stream URL and independently supported language."""
    audio_family = language_family(audio_language)
    candidates = []
    for item in items:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        if not isinstance(url, str) or not url:
            continue
        query = parse_qs(urlsplit(url).query)
        contents = [v.lower() for v in query.get("acont", [])]
        raw_track = item.get("audioTrack")
        if not isinstance(raw_track, dict):
            raw_track = item.get("audio_track")
        track = raw_track if isinstance(raw_track, dict) else {}
        track_id = str(track.get("id") or "")
        labels = [str(record.get(key) or "").lower() for record in (item, track)
                  for key in ("displayName", "display_name", "format_note", "kind", "type", "audioTrackType")]
        if (any("dubbed" in value for value in (*contents, *labels, track_id.lower()))
                or any(record.get(key) is True for record in (item, track)
                       for key in ("isAutoDubbed", "is_auto_dubbed", "isDubbed", "is_dubbed"))):
            continue
        original = (
            any("original" in value for value in (*labels, track_id.lower()))
            or track_id.endswith(".4")
            or any(record.get(key) is True for record in (item, track)
                   for key in ("isOriginal", "is_original", "isOriginalAudio"))
        )
        language = (track.get("language") or track.get("languageCode")
                    or item.get("language") or item.get("code") or track_id.split(".")[0])
        family = language_family(language)
        if not family:
            language = None
        matches_audio = audio_family is not None and family == audio_family
        rank = 3 if "original" in contents else 2 if original else 1 if matches_audio else 0
        candidates.append((rank, url, language))
    if not candidates:
        return None, audio_language, False
    ranked = max(candidate[0] for candidate in candidates)
    # Rank 0 has no original marker and no independent audio-language match.
    # A single leftover stream is still unverified; yt-dlp must fetch the original.
    if ranked == 0:
        return None, audio_language, False
    best = [(url, language) for rank, url, language in candidates if rank == ranked]
    labeled = [(url, lang) for url, lang in best if lang is not None]
    families = {language_family(lang) for _, lang in labeled}
    if len(families) > 1:
        return None, None, True
    if audio_family is not None and families and families != {audio_family}:
        return None, None, True
    if labeled:
        url, language = labeled[0]
        return url, language, False
    return best[0][0], audio_language, False


# 创建调试目录
DEBUG_DIR = create_debug_dir()

class YoutubeDownloader(BaseDownloader):
    """
    Youtube视频下载器
    优先使用 youtube-transcript-api 获取字幕，失败后才使用 yt-dlp 下载视频
    """
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # 初始化 YouTube Transcript API
        self.ytt_api = YouTubeTranscriptApi()
        # 延迟初始化 yt-dlp 配置构建器
        self._ytdlp_builder: YtdlpConfigBuilder | None = None
        # 延迟初始化 YouTube API Server 客户端
        self._youtube_api_client = None
        self._init_youtube_api_client()

        # 🆕 实例级缓存（生命周期 = 任务生命周期）
        # 用途：避免同一任务内的重复 TikHub API 请求
        # 场景：get_video_info() 和 _get_subtitle_result_with_tikhub_api() 复用同一次 API 响应
        self._cached_video_info: dict[str, dict] = {}

    @property
    def ytdlp_builder(self) -> YtdlpConfigBuilder:
        """延迟初始化并返回 yt-dlp 配置构建器"""
        if self._ytdlp_builder is None:
            self._ytdlp_builder = YtdlpConfigBuilder(self.config)
        return self._ytdlp_builder

    @property
    def subtitle_policy(self) -> str:
        return self.config.get("youtube", {}).get("subtitle_policy", "original_only")

    def _init_youtube_api_client(self):
        """
        初始化 YouTube API Server 客户端（如果配置启用）
        """
        api_config = self.config.get("youtube_api_server", {})
        if api_config.get("enabled"):
            try:
                from .youtube_api_client import YouTubeApiClient
                self._youtube_api_client = YouTubeApiClient(
                    {**api_config, "subtitle_policy": self.subtitle_policy}
                )
                logger.info("[youtube] API Server client initialized")
            except Exception as e:
                logger.error(f"[youtube] Failed to initialize API Server client: {e}")
                self._youtube_api_client = None

    @property
    def use_api_server(self) -> bool:
        """是否使用 YouTube API Server"""
        return self._youtube_api_client is not None

    def fetch_for_transcription(self, url: str, use_speaker_recognition: bool = False) -> dict:
        """
        一次性获取 YouTube 视频的所有转录所需资源（仅当启用 API Server 时使用）

        该方法通过一次 API 请求获取视频信息、字幕或音频，避免多次请求。
        根据 use_speaker_recognition 参数决定请求策略：
        - True 或字幕策略为 off: 必须下载音频
        - False: 优先获取获准的字幕；否则获取音频

        Args:
            url: 视频 URL
            use_speaker_recognition: 是否需要说话人识别

        Returns:
            dict: 包含以下字段：
                - video_id: str
                - video_title: str
                - author: str
                - description: str
                - platform: "youtube"
                - transcript: str | None (字幕文本，已解析为纯文本)
                - transcript_segments: list | None (SRT 时间戳分段；无则 None)
                - transcript_metadata: dict | None (字幕来源证据)
                - audio_path: str | None (本地音频文件路径)
                - need_transcription: bool (是否需要调用转录服务)

        Raises:
            RuntimeError: 未启用 API Server
            YouTubeApiError: API 调用失败（不会降级到其他方式）
        """
        if not self.use_api_server:
            raise RuntimeError("YouTube API Server not enabled")

        video_id = self._extract_video_id(url)
        logger.info(
            f"[youtube] fetch_for_transcription: video_id={video_id}, "
            f"use_speaker_recognition={use_speaker_recognition}"
        )

        include_audio = use_speaker_recognition or self.subtitle_policy == "off"
        include_transcript = not include_audio

        # 调用 API（一次请求获取所有信息）
        result = self._youtube_api_client.create_and_wait(
            video_id,
            include_audio=include_audio,
            include_transcript=include_transcript
        )

        # 提取视频信息
        video_info = result.video_info
        video_title = video_info.title if video_info else f"youtube_{video_id}"
        author = video_info.author if video_info else ""
        description = video_info.description if video_info else ""

        transcript = self._youtube_api_client.read_task_subtitle(result) if include_transcript else None
        audio_path = None
        if transcript is None:
            if (include_transcript and result.has_transcript and not result.audio_fallback
                    and result.transcript and (not result.audio or not result.audio.url)):
                # The server offered a subtitle excluded by the local policy. Request its audio explicitly.
                result = self._youtube_api_client.create_and_wait(
                    video_id, include_audio=True, include_transcript=False
                )
            if not result.audio or not result.audio.url:
                from .youtube_api_errors import YouTubeApiError, ErrorCode
                raise YouTubeApiError(ErrorCode.UNEXPECTED, "No usable transcript or audio returned by API")
            audio_path = self._youtube_api_client.download_to_local(
                result.audio.url, max_bytes=self.max_download_bytes
            )

        return {
            "video_id": video_id,
            "video_title": video_title,
            "author": author,
            "description": description,
            "platform": "youtube",
            "transcript": transcript.text if transcript is not None else None,
            "transcript_segments": transcript.segments if transcript is not None else None,
            "transcript_metadata": transcript.metadata if transcript is not None else None,
            "audio_path": audio_path,
            "need_transcription": transcript is None,
        }

    def can_handle(self, url):
        """
        判断是否可以处理该URL
        
        参数:
            url: 视频URL
            
        返回:
            bool: 是否可以处理
        """
        from urllib.parse import urlparse

        from ..utils.url_parser import _host_matches_suffix

        host = (urlparse(url).hostname or "").lower()
        return _host_matches_suffix(host, "youtube.com") or _host_matches_suffix(host, "youtu.be")
    
    def _extract_video_id(self, url):
        """
        从URL中提取视频ID

        参数:
            url: 视频URL

        返回:
            str: 视频ID
        """
        # 纯函数、无 I/O：短链展开只发生在 URLParser 受理边界（issue #463），
        # youtu.be 的 ID 就在路径里，直接字符串提取。
        # 从URL中提取视频ID
        from urllib.parse import parse_qs, urlparse

        from ..utils.url_parser import _host_matches_suffix

        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        candidate = None
        if _host_matches_suffix(host, "youtube.com"):
            path = parsed.path or ""
            if path.rstrip("/") == "/watch":
                values = parse_qs(parsed.query).get("v") or []
                candidate = values[0] if values else None
            else:
                for prefix in ("/shorts/", "/live/", "/embed/"):
                    if path.startswith(prefix):
                        candidate = _single_path_segment(path[len(prefix):])
                        break
        elif _host_matches_suffix(host, "youtu.be"):
            candidate = _single_path_segment((parsed.path or "").lstrip("/"))

        if candidate and _YOUTUBE_VIDEO_ID_RE.fullmatch(candidate):
            return candidate

        logger.error(f"无法从URL中提取Youtube视频ID: {url}")
        raise ValueError(f"无法从URL中提取Youtube视频ID: {url}")
    
    def extract_video_id(self, url):
        """
        从URL中提取视频ID的公共方法
        
        参数:
            url: 视频URL
        返回:
            str: 视频ID
        """
        return self._extract_video_id(url)
    
    def get_video_info(self, url):
        """
        获取视频信息，直接使用 TikHub API（避免 yt-dlp 触发机器人风控）

        使用实例级缓存避免重复 API 请求（任务内有效）

        参数:
            url: 视频URL

        返回:
            dict: 包含视频信息的字典
        """
        try:
            # 提取视频ID
            video_id = self._extract_video_id(url)

            # 🆕 检查实例缓存（避免同一任务内的重复请求）
            if video_id in self._cached_video_info:
                logger.debug(f"[实例缓存命中] 使用缓存的视频信息: {video_id}")
                return self._cached_video_info[video_id]

            # 实例缓存未命中，调用 TikHub API
            logger.info(f"[API请求] 调用 TikHub API 获取 YouTube 视频信息: {video_id}")
            endpoint = f"/api/v1/youtube/web/get_video_info"
            params = {"video_id": video_id}
            
            logger.info(f"调用TikHub API获取YouTube视频信息: video_id={video_id}")
            response = self.make_api_request(endpoint, params)
            
            # 生成时间戳前缀
            timestamp_prefix = datetime.datetime.now().strftime("%y%m%d-%H%M%S")
            
            # 记录API响应摘要，帮助调试
            if isinstance(response, dict):
                response_code = response.get("code")
                response_msg = response.get("message", "无消息")
                logger.info(f"API响应状态: {response_code}, 消息: {response_msg}")
                
                # 保存完整响应到文件，用于调试
                debug_file = os.path.join(DEBUG_DIR, f"{timestamp_prefix}_debug_youtube_{video_id}.json")
                with open(debug_file, 'w', encoding='utf-8') as f:
                    json.dump(response, f, ensure_ascii=False, indent=2)
                logger.debug(f"API完整响应已保存到: {debug_file}")
            
            # 检查响应格式并提供详细错误信息
            if not isinstance(response, dict):
                logger.error(f"API返回格式错误，预期字典，实际: {type(response)}")
                raise ValueError("API返回格式错误，无法解析响应")
            
            # TikHub API成功响应时返回code=200
            if response.get("code") != 200:
                error_msg = response.get("message", "未知错误")
                logger.error(f"API返回错误代码: {response.get('code')}, 错误信息: {error_msg}")
                
                # 保存错误响应到文件
                error_file = os.path.join(DEBUG_DIR, f"{timestamp_prefix}_error_youtube_{video_id}.json")
                with open(error_file, 'w', encoding='utf-8') as f:
                    json.dump(response, f, ensure_ascii=False, indent=2)
                logger.debug(f"错误响应已保存到: {error_file}")
                
                raise ValueError(f"获取YouTube视频信息失败: {error_msg}")
            
            # 检查data字段
            if not response.get("data"):
                logger.error("API响应中缺少data字段或格式不正确")
                
                # 保存错误响应到文件
                error_file = os.path.join(DEBUG_DIR, f"{timestamp_prefix}_error_data_youtube_{video_id}.json")
                with open(error_file, 'w', encoding='utf-8') as f:
                    json.dump(response, f, ensure_ascii=False, indent=2)
                
                raise ValueError("API响应数据格式错误，缺少必要字段")
            
            # 提取必要信息
            data = response.get("data", {})
            
            # 视频标题
            video_title = data.get("title", "")
            if not video_title or video_title.strip() == "":
                video_title = f"youtube_{video_id}"
                logger.warning(f"未找到视频标题，使用ID作为标题: {video_title}")
            
            # 视频作者
            author = data.get("channel", {}).get("name", "未知作者")
            
            # 视频描述
            description = data.get("description") or ""
            
            logger.info(f"获取到视频信息: 标题='{video_title}', 作者='{author}', 描述长度={len(description)}")
            
            audio_language = (data.get("original_audio_language") or data.get("originalAudioLanguage")
                              or data.get("audio_language") or data.get("audioLanguage"))
            if not language_family(audio_language):
                audio_language = None
            download_url, audio_language, audio_language_conflict = _tikhub_original_audio(
                (data.get("audios") or {}).get("items") or [], audio_language
            )
            if not download_url:
                logger.warning("[youtube] No usable TikHub original audio: video_id={}", video_id)

            filename = f"youtube_{video_id}_{int(time.time())}.m4a" if download_url else None
            
            result = {
                "video_id": video_id,
                "video_title": video_title,
                "author": author,
                "description": description,
                "download_url": download_url,
                "filename": filename,
                "platform": "youtube",
                "subtitle_items": (data.get("subtitles") or {}).get("items") or [],
                "audio_language": audio_language,
                "audio_language_conflict": audio_language_conflict,
                "download_method": "tikhub",
            }

            # 🆕 缓存到实例变量（仅在当前任务内有效，任务结束自动释放）
            self._cached_video_info[video_id] = result
            logger.info(f"[缓存保存] 视频信息已缓存到实例: {video_id}")
            logger.info(f"成功获取YouTube视频信息: ID={video_id}")
            return result
                
        except Exception as e:
            logger.exception(f"获取YouTube视频信息异常: {str(e)}")
            raise
    
    def get_subtitle(self, url):
        """
        获取字幕纯文本（向后兼容入口）。

        薄委托 get_subtitle_result()：统一走同一套优先级 / 回退策略，
        只取其中的 text 字段。需要时间戳分段的调用方应直接使用
        get_subtitle_result()。

        参数:
            url: 视频URL

        返回:
            str | None: 字幕文本；无字幕时返回 None
        """
        result = self.get_subtitle_result(url)
        return result.text if result else None

    def get_subtitle_result(self, url, *, title=None, description=None):
        """Fetch an admitted transcript with timestamps and source provenance."""
        if self.subtitle_policy == "off":
            return None
        video_id = self._extract_video_id(url)
        if not video_id:
            return None

        if self.use_api_server:
            try:
                result = self._youtube_api_client.fetch_transcript_result(video_id)
            except Exception as api_error:
                logger.warning(f"YouTube API Server subtitle fetch failed; using TikHub: {api_error}")
            else:
                return result if result and (result.text.strip() or result.segments) else None
        else:
            info = self._cached_video_info.get(video_id, {})
            if info.get("audio_language_conflict"):
                return None
            result = self._fetch_youtube_transcript_result(
                video_id,
                title=title or info.get("video_title", ""),
                description=description or info.get("description", ""),
                audio_language=info.get("audio_language"),
            )
            if result == "TRANSCRIPTS_DISABLED":
                return None
            if isinstance(result, SubtitleResult) and (result.text.strip() or result.segments):
                return result
        return self._get_subtitle_result_with_tikhub_api(url, title=title, description=description)

    def _fetch_metadata(self, url: str, video_id: str) -> VideoMetadata:
        if self.use_api_server:
            try:
                result = self._youtube_api_client.fetch_video_info(video_id)
                info = result.video_info
                title = info.title or f"youtube_{video_id}"
                author = info.author or ""
                description = info.description or ""

                extra = {
                    "duration": info.duration,
                    "channel_id": info.channel_id,
                    "upload_date": info.upload_date,
                    "view_count": info.view_count,
                    "thumbnail": info.thumbnail,
                    "cached": result.cached,
                    "metadata_source": result.metadata_source,
                    "fetched_at": result.fetched_at,
                }

                logger.info(
                    f"[youtube-api] Metadata fetched: video_id={result.video_id}, "
                    f"title={title[:50]}"
                )
                return VideoMetadata(
                    video_id=result.video_id or video_id,
                    platform="youtube",
                    title=title,
                    author=author,
                    description=description,
                    extra=extra,
                )
            except Exception as e:
                logger.warning(
                    f"[youtube-api] Metadata fetch failed, fallback to TikHub: {e}"
                )

        info = self.get_video_info(url)
        return VideoMetadata(
            video_id=info.get("video_id", video_id),
            platform=info.get("platform", "youtube"),
            title=info.get("video_title", ""),
            author=info.get("author", ""),
            description=info.get("description", ""),
        )

    def _fetch_download_info(self, url: str, video_id: str) -> DownloadInfo:
        info = self.get_video_info(url)
        filename = info.get("filename")
        file_ext = None
        if filename and "." in filename:
            file_ext = filename.rsplit(".", 1)[-1]
        extra = {}
        if info.get("download_method"):
            extra["download_method"] = info.get("download_method")
        return DownloadInfo(
            download_url=info.get("download_url"),
            file_ext=file_ext,
            filename=filename,
            subtitle_url=None,
            extra=extra,
        )
    
    def _fetch_youtube_transcript(self, video_id):
        """
        使用 youtube-transcript-api 获取字幕（向后兼容的纯文本入口）

        内部委托给 _fetch_youtube_transcript_result()：成功时只取其中的纯
        文本部分，控制信号哨兵字符串（"IP_BLOCKED" / "TRANSCRIPTS_DISABLED"）
        和 None 原样透传，保持历史返回值不变。
        """
        result = self._fetch_youtube_transcript_result(video_id)
        if isinstance(result, SubtitleResult):
            return result.text
        return result

    def _fetch_youtube_transcript_result(self, video_id, *, title="", description="", audio_language=None):
        """Select from the local catalog and fetch that exact track without relisting."""
        try:
            transcripts = list(self.ytt_api.list(video_id))
            # The library exposes the timed-text URL only on the listed object's private field.
            tracks = [SubtitleTrack(t.language_code, getattr(t, "_url", ""), t.is_generated)
                      for t in transcripts]
            selected = choose_subtitle(
                tracks, audio_language=audio_language, title=title,
                description=description, policy=self.subtitle_policy,
            )
            if selected is None:
                return None
            track, metadata = selected
            transcript = transcripts[tracks.index(track)]
            result = self._build_subtitle_result_from_snippets(transcript.fetch())
            if result.text.strip() or result.segments:
                result.metadata = metadata
                return result
        except TranscriptsDisabled:
            logger.info(f"视频 {video_id} 字幕已被禁用")
            return "TRANSCRIPTS_DISABLED"
        except VideoUnavailable:
            logger.warning(f"视频 {video_id} 不可用")
        except IpBlocked:
            logger.error(f"IP 被 YouTube 阻止，无法获取视频 {video_id} 的字幕")
            return "IP_BLOCKED"
        except Exception as e:
            logger.warning(f"无法获取视频 {video_id} 的字幕: {e}")
        return None

    def _build_subtitle_result_from_snippets(self, fetched_transcript) -> SubtitleResult:
        """
        将 youtube-transcript-api 返回的字幕条目转换为 SubtitleResult

        文本拼接逻辑（item.text.strip() 后用空格 join）与历史版本逐字节一致；
        时间戳（item.start / item.duration）提取是独立的容错步骤，按条目
        (per-item) 容错：单条 snippet 的 .start / .duration 缺失或数值非法，
        只会让该条的 start_time / end_time 置为 None，不会连累其余条目、也
        不会让整个 segments 降级为 None（文本永不丢失的不变式：segments 一旦
        非 None，所有条目的文本必须都在其中）。只有全部条目都没有文本时，
        segments 才会是 None。

        参数:
            fetched_transcript: 可迭代的字幕条目（每项需有 .text 属性，
                时间戳分段额外需要 .start / .duration 属性）

        返回:
            SubtitleResult
        """
        # 只迭代一次原始数据（部分实现可能是一次性迭代器），文本与时间戳
        # 分别从同一份缓存列表中提取，避免二次迭代导致数据丢失
        raw_items = list(fetched_transcript)

        text_parts = [item.text.strip() for item in raw_items]
        text = ' '.join(text_parts)

        candidate_segments = []
        for item in raw_items:
            # start_time 单独解析：缺失属性 / 非数字 / 非有限值（inf、nan）/
            # 超出 float 可表示范围的天文数字（如反序列化后的 10**400，
            # float() 转换会抛 OverflowError 而不是静默变成 inf——因为
            # int->float 与 str->float 走不同的转换路径，只有前者会溢出
            # 抛异常）都视为该条时间不可用，置 None，但绝不影响 text 的保留。
            #
            # bool 必须在 float() 之前显式排除（gate-r21 P3）：bool 是 int
            # 的子类，float(True) == 1.0、float(False) == 0.0 会被 float()
            # 静默当成合法的小数值时间戳接受，但上游（无论是库本身的缺陷
            # 数据，还是反序列化混入的脏值）传来的 bool 从不代表真实时间，
            # 与统一适配器 transcriber.segments.parse_time_to_seconds
            # "bool 一律拒绝"的口径保持一致，这里显式拒绝。判断必须留在
            # try 内部（借用 TypeError 走进已有的 except 分支）：`.start`
            # 属性本身也可能缺失，判断必须和属性访问共享同一层异常保护，
            # 不能在 try 之外单独访问 item.start，否则会把"属性缺失"这种
            # 本该被容忍的场景变成未捕获异常。
            try:
                if isinstance(item.start, bool):
                    raise TypeError("start is bool, not a genuine time value")
                start_time = float(item.start)
                if not math.isfinite(start_time):
                    start_time = None
            except (AttributeError, TypeError, ValueError, OverflowError):
                start_time = None

            # 负 start 在派生 end_time 之前立刻清洗（不能等到最后统一调用
            # sanitize_time_pair 才清洗）：end_time = start_time + duration，
            # 若在 start_time 还带着非法负值时就用它计算 end，一个负 start
            # （如 -5）配上足够大的正 duration（如 10）会算出看似合法的正数
            # end（5），而这个 end 本身毫无意义——它是从一个已知非法的起点
            # 派生出来的，不能因为数值本身非负就蒙混过关。提前清洗保证
            # end_time 只可能从"已验证合法的 start_time"派生。
            if start_time is not None and start_time < 0:
                start_time = None

            # end_time 依赖 start_time + duration，两者任一不可用则整体置 None；
            # duration 同样可能是天文数字，同上需要捕获 OverflowError。同样
            # 要先排除 bool（理由同 start_time 的处理，见上方注释）——
            # float(True)/float(False) 若不拦截会被当成合法的 1 秒/0 秒时长。
            # 判断同样留在 try 内部：`.duration` 属性本身可能缺失（见
            # FakeSnippetMissingDuration 场景），不能在 try 之外单独访问。
            end_time = None
            if start_time is not None:
                try:
                    if isinstance(item.duration, bool):
                        raise TypeError("duration is bool, not a genuine time value")
                    duration = float(item.duration)
                    if math.isfinite(duration):
                        # start_time 与 duration 各自有限，不代表二者之和有限：
                        # float 加法不像 int->float 转换那样会抛 OverflowError，
                        # 而是静默饱和为 inf（如二者均为 1e308）。相加后必须
                        # 再校验一次，非有限值同样置 None，维持“时间字段要么
                        # None 要么有限非负”的不变式
                        candidate_end_time = start_time + duration
                        if math.isfinite(candidate_end_time):
                            end_time = candidate_end_time
                except (AttributeError, TypeError, ValueError, OverflowError):
                    end_time = None

            # 负值与区间倒挂校验：负 start / 负 duration（体现为负 end 或
            # end < start）一律诚实降级为 None，绝不影响文本保留（详见
            # sanitize_time_pair 文档）
            start_time, end_time = sanitize_time_pair(start_time, end_time)

            candidate_segments.append({
                "start_time": start_time,
                "end_time": end_time,
                "text": item.text.strip(),
            })

        segments = candidate_segments or None

        return SubtitleResult(text=text, segments=segments)

    def _get_subtitle_result_with_tikhub_api(self, url, *, title=None, description=None):
        """Admit from the full TikHub subtitle catalog before any XML download."""
        try:
            video_id = self._extract_video_id(url)
            video_info = self._cached_video_info.get(video_id) or self.get_video_info(url)
            if video_info.get("audio_language_conflict"):
                return None
            tracks = []
            for item in video_info.get("subtitle_items", []):
                if not (subtitle_url := item.get("url")):
                    continue
                query = parse_qs(urlsplit(subtitle_url).query)
                language = item.get("code") or item.get("language_code") or query.get("lang", [""])[0]
                code = language.lower()
                vss_id = str(item.get("vssId") or item.get("vss_id") or "")
                is_auto = (item.get("is_auto") is True or item.get("isAuto") is True
                           or item.get("isAutoGenerated") is True or item.get("is_generated") is True
                           or item.get("kind") == "asr" or "asr" in query.get("kind", [])
                           or code.startswith("a.") or code.endswith("-orig") or vss_id.startswith("a."))
                tracks.append(SubtitleTrack(language, subtitle_url, is_auto, is_translated_track(item, subtitle_url)))
            selected = choose_subtitle(
                tracks, audio_language=video_info.get("audio_language"),
                title=title or video_info.get("video_title", ""),
                description=description or video_info.get("description", ""), policy=self.subtitle_policy,
            )
            if selected is None:
                return None
            track, metadata = selected
            response = requests.get(track.url, timeout=30)
            response.raise_for_status()

            xml_content = response.text

            # 生成时间戳前缀
            timestamp_prefix = datetime.datetime.now().strftime("%y%m%d-%H%M%S")

            # 保存字幕XML到文件，用于调试
            video_id = video_info.get("video_id")
            subtitle_file = os.path.join(DEBUG_DIR, f"{timestamp_prefix}_subtitle_youtube_{video_id}.xml")
            with open(subtitle_file, 'w', encoding='utf-8') as f:
                f.write(xml_content)
            logger.debug(f"字幕内容已保存到: {subtitle_file}")

            result = self._parse_youtube_subtitle_xml(xml_content)
            if result and (result.text.strip() or result.segments):
                result.metadata = metadata
                return result
            return None
        except Exception as e:
            logger.exception(f"TikHub API 获取字幕异常: {str(e)}")
            return None
    
    def _parse_youtube_subtitle_xml(self, xml_content):
        """
        解析YouTube字幕XML

        文本提取算法与历史版本逐字节兼容（按 start 排序后拼接）；时间戳分段
        提取是独立的容错步骤，按条目 (per-item) 容错："start"/"dur" 属性缺失
        或格式错误只会让该条的 start_time / end_time 置为 None，不会连累其余
        条目、也不会让整个 segments 降级为 None（容错铁律：时间解析失败绝不
        能影响文本提取；文本永不丢失：segments 一旦非 None，所有有文本的条目
        必须都在其中）。

        注（gate-r21 P3 排查结论）：本路径天然不受 bool 时间值污染——下方
        `start_raw`/`dur_raw` 全部来自 `Element.get("start"/"dur")`，
        ElementTree 对 XML 属性的取值恒为 `str`（属性缺失时才是 `None`），
        不存在 `youtube-transcript-api` 那个 snippet 对象路径里"库返回的
        属性可能是任意 Python 类型（含 bool）"的问题，因此无需、也不会加
        `isinstance(..., bool)` 判断——`float("True")` 本身就会因
        `ValueError` 走进下方已有的 except 分支，按现有"格式错误->None"的
        容错逻辑处理，不会被误判成合法时间。

        参数:
            xml_content: XML字幕内容

        返回:
            SubtitleResult | None: 解析成功返回 SubtitleResult（text 逐字节兼容
            旧版，segments 可能为 None）；XML 本身无法解析时返回 None（与历史
            行为一致）
        """
        try:
            root = ET.fromstring(xml_content)

            # 提取文本内容与原始时间属性字符串。start/dur 在此处不做数值转换，
            # 也不做默认值填充——`.get()` 不传 default，属性缺失时得到 None，
            # 而不是伪造成字符串 "0"。伪造成 "0" 会在下方解析出一个虚假的
            # "起点为 0" 或"零时长"时间戳，违反"坏/缺时间 -> None"的不变式。
            # 属性缺失与格式错误统一交给下方独立的时间戳分段提取步骤处理
            # （两者都会走 except 分支，最终落到 None，不影响文本提取）。
            raw_items = []
            for text_element in root.findall(".//text"):
                # XML has already decoded its own entities; decode the remaining
                # HTML layer once, preserving any further literal entity text.
                raw_items.append({
                    "start_raw": text_element.get("start"),
                    "dur_raw": text_element.get("dur"),
                    "content": html.unescape(text_element.text or "").strip(),
                })

            # 按开始时间排序；无法解析为数字的 start（含属性缺失的 None）视为
            # 0，仅用于决定排序位置，不影响下方 start_time 字段本身的 None 判定。
            # 非有限值（nan/inf）同样视为 0：float("nan") 不会抛异常，若不校验
            # isfinite 会把字面量 nan 当作排序 key 直接喂给 sort()——NaN 与任何
            # 数比较恒为 False，会破坏其它合法条目之间原本正确的相对顺序（不只
            # 是这条脏数据自己排错位置），而不仅仅是不可解析字符串那种能被
            # except 捕获的情况。
            def _safe_start(item):
                try:
                    value = float(item["start_raw"])
                except (TypeError, ValueError):
                    return 0.0
                return value if math.isfinite(value) else 0.0

            raw_items.sort(key=_safe_start)

            # 合并字幕文本（与历史行为保持逐字节一致）
            merged_text = ""
            for item in raw_items:
                if item["content"]:
                    merged_text += item["content"] + " "
            text = merged_text.strip()

            # 独立提取时间戳分段：按条目容错，单条 start/dur 属性非法只影响
            # 该条的时间字段，不影响上面已经算好的 text，也不连累其余条目；
            # 外层 try/except 是最后一道防线，兜底任何未预料的异常，同样只让
            # segments 降级为 None，绝不影响 text
            segments = None
            try:
                candidate_segments = []
                for item in raw_items:
                    if not item["content"]:
                        continue

                    # start_time 单独解析：非数字 / 非有限值（inf、nan）都视为
                    # 该条时间不可用，置 None，但绝不影响文本的保留
                    try:
                        start = float(item["start_raw"])
                        if not math.isfinite(start):
                            start = None
                    except (TypeError, ValueError):
                        start = None

                    # 负 start 在派生 end 之前立刻清洗（同 snippet 路径的处理，见
                    # _build_subtitle_result_from_snippets 的同名注释）：负 start
                    # 配正 duration 可能算出一个看似合法的正 end，但那是从已知
                    # 非法的起点派生出来的，不能放行——必须先清洗 start，end
                    # 只从已验证合法的 start 派生
                    if start is not None and start < 0:
                        start = None

                    # end_time 依赖 start + duration，两者任一不可用则整体置 None
                    end = None
                    if start is not None:
                        try:
                            duration = float(item["dur_raw"])
                            if math.isfinite(duration):
                                # start 与 duration 各自有限，不代表二者之和有限：
                                # float 加法不像 int->float 转换那样会抛
                                # OverflowError，而是静默饱和为 inf（如二者均
                                # 为 1e308）。相加后必须再校验一次，非有限值
                                # 同样置 None，维持“时间字段要么 None 要么有限
                                # 非负”的不变式
                                candidate_end = start + duration
                                if math.isfinite(candidate_end):
                                    end = candidate_end
                        except (TypeError, ValueError):
                            end = None

                    # 负值与区间倒挂校验：负 start / 负 duration（体现为负
                    # end 或 end < start）一律诚实降级为 None，绝不影响文本
                    # 保留（详见 sanitize_time_pair 文档）
                    start, end = sanitize_time_pair(start, end)

                    candidate_segments.append({
                        "start_time": start,
                        "end_time": end,
                        "text": item["content"],
                    })
                segments = candidate_segments or None
            except Exception as e:
                logger.warning(f"YouTube字幕XML时间戳解析失败，segments 置空: {e}")
                segments = None

            logger.info(f"成功解析YouTube字幕，共{len(raw_items)}段")
            return SubtitleResult(text=text, segments=segments)
        except Exception as e:
            logger.exception(f"解析Youtube字幕XML异常: {str(e)}")
            return None
    
    def download_video_with_priority(self, url, video_info=None):
        """
        按优先级下载视频：优先使用yt-dlp，备用TikHub API
        
        参数:
            url: 视频URL
            video_info: 视频信息（可选，如果提供则使用其中的下载方法信息）
            
        返回:
            str: 本地文件路径，失败返回None
        """
        logger.info(f"开始按优先级下载YouTube视频: {url}")
        
        # 首先尝试yt-dlp下载
        try:
            logger.info("优先使用yt-dlp下载...")
            audio_result = self.download_audio_for_transcription(url)
            if audio_result and audio_result.get("audio_path"):
                logger.info(f"yt-dlp下载成功: {audio_result['audio_path']}")
                return audio_result["audio_path"]
            else:
                logger.warning("yt-dlp下载失败或未返回有效路径")
        except Exception as e:
            logger.warning(f"yt-dlp下载异常: {e}")
        
        # 如果yt-dlp失败，尝试使用TikHub API
        if video_info:
            download_url = video_info.get("download_url")
            filename = video_info.get("filename")

            if download_url and filename:
                logger.info("降级使用TikHub API下载...")
                try:
                    local_file = self.download_file(download_url, filename)
                    if local_file:
                        logger.info(f"TikHub API下载成功: {local_file}")
                        return local_file
                    else:
                        logger.error("TikHub API下载失败")
                except Exception as e:
                    logger.error(f"TikHub API下载异常: {e}")
            else:
                logger.warning("video_info 中没有 TikHub API 下载信息，无法使用备用下载方式")
        else:
            logger.warning("没有提供video_info，无法使用TikHub API备用下载")
        
        logger.error(f"所有下载方式均失败: {url}")
        return None
    
    def download_audio_for_transcription(self, url):
        """
        使用 yt-dlp 下载音频用于转录

        下载策略:
        1. 如果 cookie 可用，先尝试带 cookie 下载
        2. 带 cookie 失败且允许 fallback，降级为无 cookie 下载
        3. 返回结果或 None

        参数:
            url: 视频URL

        返回:
            dict: 包含音频文件路径和视频信息的字典，失败返回 None
        """
        video_id = self._extract_video_id(url)
        if not video_id:
            logger.error("[youtube] Failed to extract video ID")
            return None

        # 策略1: 尝试带 cookie 下载
        if self.ytdlp_builder.is_cookie_available():
            logger.info(f"[youtube] Starting download (with cookie): {video_id}")
            result = self._download_with_ytdlp(video_id, use_cookie=True)
            if result:
                return result

            logger.warning(f"[youtube] Download with cookie failed: {video_id}")

            # 检查是否允许降级
            if not self.ytdlp_builder.should_fallback():
                logger.error(f"[youtube] Fallback disabled, download aborted: {video_id}")
                return None

            logger.info(f"[youtube] Falling back to cookie-less download: {video_id}")

        # 策略2: 无 cookie 下载
        logger.info(f"[youtube] Starting download (without cookie): {video_id}")
        return self._download_with_ytdlp(video_id, use_cookie=False)

    def _enforce_written_byte_limit(self, temp_dir) -> None:
        """yt-dlp 落盘产物按同一字节上限复查；超限立即抛错（调用方删目录）。"""
        for path in Path(temp_dir).rglob("*"):
            if path.is_file():
                check_written_bytes("ytdlp", path.stat().st_size, self.max_download_bytes)

    def _download_with_ytdlp(self, video_id: str, use_cookie: bool = False) -> dict | None:
        """
        执行 yt-dlp 下载

        参数:
            video_id: YouTube 视频 ID
            use_cookie: 是否使用 cookie

        返回:
            dict: 包含音频文件路径和视频信息的字典，失败返回 None
        """
        temp_dir = None
        try:
            # 创建临时目录（落在当前任务目录下，随任务结束一并清理，不再泄漏到系统 /tmp）
            temp_dir = tempfile.mkdtemp(dir=str(self.temp_manager.get_current_task_dir()))
            output_template = str(Path(temp_dir) / f"{video_id}.%(ext)s")
            output_path = str(Path(temp_dir) / f"{video_id}.mp3")

            # 使用配置构建器获取 yt-dlp 选项
            ydl_opts = self.ytdlp_builder.build_download_opts(
                output_template=output_template,
                use_cookie=use_cookie,
                audio_only=True
            )

            cookie_status = "with cookie" if (use_cookie and self.ytdlp_builder.is_cookie_available()) else "without cookie"
            video_url = f"https://www.youtube.com/watch?v={video_id}"
            logger.info(f"[youtube] yt-dlp downloading ({cookie_status}): {video_url}")

            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(video_url, download=True)
                logger.info(f"[youtube] yt-dlp extract info success: {info.get('title', 'Unknown')}")

            # 真实写入边界复查：进度钩子之外的落盘产物同样受同一个字节上限约束
            self._enforce_written_byte_limit(temp_dir)

            # 查找下载的音频文件
            if Path(output_path).exists():
                logger.info(f"[youtube] Audio file generated: {output_path}")
                return {
                    "audio_path": output_path,
                    "video_title": info.get('title', f'youtube_{video_id}'),
                    "author": info.get('channel', '未知作者'),
                    "description": info.get('description', '')
                }

            # 查找其他格式
            for file in Path(temp_dir).glob(f"{video_id}.*"):
                if file.suffix in ['.mp3', '.m4a', '.wav', '.webm', '.opus']:
                    logger.info(f"[youtube] Found audio file: {file}")
                    return {
                        "audio_path": str(file),
                        "video_title": info.get('title', f'youtube_{video_id}'),
                        "author": info.get('channel', '未知作者'),
                        "description": info.get('description', '')
                    }

            logger.error(f"[youtube] Audio file not found after download: {video_id}")
            return None

        except DownloadSizeLimitExceeded:
            logger.error(f"[youtube] Download aborted at size limit: {video_id}")
            shutil.rmtree(temp_dir, ignore_errors=True)
            return None

        except Exception as e:
            error_str = str(e)
            if "403" in error_str or "Forbidden" in error_str:
                logger.error(f"[youtube] yt-dlp download forbidden (403)")
            elif "Sign in" in error_str or "age" in error_str.lower():
                logger.error(f"[youtube] Video requires authentication or age verification")
            else:
                logger.error(f"[youtube] yt-dlp download error: {e}")
            return None
