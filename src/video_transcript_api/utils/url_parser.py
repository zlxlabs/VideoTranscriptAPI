"""
URL 解析器模块

提供统一的 URL 解析功能，用于提取平台信息和视频 ID，
支持多种平台和短链接自动解析。

短链展开的唯一受理边界就是本模块（issue #463）：其它任何位置（下载器、
worker）都不再自己发短链请求，也不再把短码当 video_id 放行。
"""

import re
import hashlib
from dataclasses import dataclass
from typing import Optional
from urllib.parse import parse_qs, urljoin, urlparse, urlencode, urlunparse

import requests
import urllib3

from .logging import setup_logger
from .outbound_request_policy import (
    MAX_OUTBOUND_REDIRECTS,
    OutboundRequestRejected,
    managed_request,
)
from .url_validator import URLValidationError, validate_url_safe

# 创建日志记录器
logger = setup_logger("url_parser")


class ShortURLResolveError(Exception):
    """已知短链域名在受理边界内无法展开出规范 ``(platform, video_id)``。

    URLParser 是短链展开的唯一受理边界：已知短链域名（b23.tv /
    v.douyin.com / xhslink.com / xhslink.cn）展开失败、跳数超限、目标未通过
    SSRF 校验，或跳转后仍提取不到规范视频 ID 时抛出本异常。调用方必须
    fail-fast 拒绝该请求，绝不生成假 video_id、不落库、不入队。
    """


# Short-link expansion User-Agent (single source of truth).
# Xiaohongshu returns a login wall without a mobile UA.
SHORT_URL_USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 "
    "Mobile/15E148 Safari/604.1"
)

# Short domains that need the mobile UA for expansion. Only xhslink hosts:
# without a UA Xiaohongshu answers short-link expansion with a login wall,
# while other short domains split traffic by UA (e.g. v.douyin.com under a
# mobile UA resolves to www.iesdouyin.com, which the resolver rejects).
_SHORT_URL_UA_DOMAINS = ("xhslink.com", "xhslink.cn")


# 单次受理允许的最大跳数：与出站策略入口的跳数上限是同一个数字。
MAX_SHORT_URL_HOPS = MAX_OUTBOUND_REDIRECTS

# 平台自有域名：短链跳转目标只有**主机名**属于对应平台时，才能认定它
# 真的是规范视频身份。平台路径（如 ``/video/BV...``）本身不可信——任何
# 外部主机都可以在自己的路径或查询串里写一段长得像平台链接的文本
# （gate finding correctness.short_redirect_untrusted_host）。
_PLATFORM_HOST_SUFFIXES = {
    'youtube': ('youtube.com', 'youtu.be'),
    'bilibili': ('bilibili.com', 'b23.tv'),
    'douyin': ('douyin.com', 'iesdouyin.com'),
    'xiaohongshu': ('xiaohongshu.com', 'xhslink.com', 'xhslink.cn'),
    'xiaoyuzhou': ('xiaoyuzhoufm.com',),
    'apple_podcast': ('podcasts.apple.com',),
    'wechat_channels': ('weixin.qq.com',),
    'twitter': ('twitter.com', 'x.com'),
    'twitter_space': ('twitter.com', 'x.com'),
}


def _host_matches_suffix(host: str, suffix: str) -> bool:
    """主机名是否精确等于后缀，或以「.后缀」结尾（标签边界，不是子串）。"""
    host = (host or "").lower().rstrip(".")
    suffix = suffix.lower()
    return host == suffix or host.endswith("." + suffix)


def _host_owned_by_platform(host: str, platform: str) -> bool:
    """主机名是否属于该平台自有域名（按标签边界后缀匹配）。"""
    return any(
        _host_matches_suffix(host, suffix)
        for suffix in _PLATFORM_HOST_SUFFIXES.get(platform, ())
    )


def _platform_for_host(host: str) -> Optional[str]:
    """按解析后的真实主机名判平台；命中不了返回 None。"""
    for platform in _PLATFORM_HOST_SUFFIXES:
        if _host_owned_by_platform(host, platform):
            return platform
    return None


def _hostname(url: str) -> str:
    """返回 URL 的主机名（小写、不含端口）；无法解析时返回空串。"""
    return (urlparse(url).hostname or "").lower()


class _ManagedShortSession:
    """短链展开使用的请求对象：每一次发送都走受管出站入口。

    对外仍暴露 ``head`` / ``get`` / ``close``，所以既有的逐跳展开测试可以
    替换 ``_build_short_url_session``。真实发送不经过 requests 的自动重定向，
    地址校验、IP 钉定和跳转都由 ``managed_request`` 负责。瞬时错误的重试预算
    仍是下面这组数字，只是由本对象自己执行，而不是交给 HTTPAdapter。
    """

    def __init__(self):
        self.retry = urllib3.Retry(total=2, connect=2, read=1, backoff_factor=0.3,
                                   allowed_methods=frozenset({"HEAD", "GET"}), redirect=0)

    def head(self, url, allow_redirects=False, timeout=10, headers=None):
        return managed_request("HEAD", url, allow_redirects=allow_redirects,
                               timeout=timeout, headers=headers, retry=self.retry)

    def get(self, url, allow_redirects=False, stream=True, timeout=10, headers=None):
        return managed_request("GET", url, allow_redirects=allow_redirects,
                               timeout=timeout, headers=headers, stream=stream, retry=self.retry)

    def close(self):
        pass


def _build_short_url_session():
    """构造短链展开专用请求对象。真正的 HTTP 只从受管入口发出。"""
    return _ManagedShortSession()


def short_url_headers(url: str) -> Optional[dict]:
    """Return expansion request headers for a short URL.

    xhslink hosts get the shared mobile User-Agent; every other domain gets
    None so the request stays byte-identical to the pre-UA behaviour.
    """
    host = _hostname(url)
    if any(_host_matches_suffix(host, domain) for domain in _SHORT_URL_UA_DOMAINS):
        return {"User-Agent": SHORT_URL_USER_AGENT}
    return None

# 主机边界匹配 x.com，避免误判 notx.com / x.com.evil.com / ?q=x.com
_X_DOMAIN_RE = re.compile(
    r"(?:^|://|//|@|[\s])(?:[a-zA-Z0-9-]+\.)*x\.com(?::\d+)?(?:[/?#\s]|$)",
    re.IGNORECASE,
)


@dataclass
class ParsedURL:
    """
    解析后的 URL 信息

    Attributes:
        platform: 平台名称 (youtube/bilibili/douyin/xiaohongshu/xiaoyuzhou/apple_podcast/wechat_channels/twitter_space/twitter/generic)
        video_id: 视频ID (唯一标识)
        normalized_url: 规范化的URL（长链接格式）
        is_short_url: 是否为短链接
        original_url: 原始URL
    """
    platform: str
    video_id: str
    normalized_url: str
    is_short_url: bool
    original_url: str


class URLParser:
    """
    统一的 URL 解析器

    功能：
    1. 识别视频平台（YouTube、Bilibili、抖音等）
    2. 提取视频 ID（唯一标识）
    3. 解析短链（已知短链域名逐跳展开，是短链展开的唯一受理边界）
    4. 规范化 URL 格式

    使用示例：
        parser = URLParser()
        parsed = parser.parse("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        print(f"Platform: {parsed.platform}, Video ID: {parsed.video_id}")
    """

    # 平台 URL 模式（正则表达式）
    # 注意：使用 re.IGNORECASE 标志使匹配不区分大小写
    PATTERNS = {
        'youtube': [
            r'youtube\.com/watch\?.*?v=([a-zA-Z0-9_-]{11})(?=[&#]|$)',  # 标准链接
            r'youtu\.be/([a-zA-Z0-9_-]{11})(?=[/?#]|$)',  # 短链接
            r'youtube\.com/shorts/([a-zA-Z0-9_-]{11})(?=[/?#]|$)',  # Shorts
            r'youtube\.com/live/([a-zA-Z0-9_-]{11})(?=[/?#]|$)',  # Live
            r'youtube\.com/embed/([a-zA-Z0-9_-]{11})(?=[/?#]|$)',  # Embed
        ],
        # 注意：短链域名（b23.tv / v.douyin.com / xhslink.*）不在这里出正则。
        # 把短码当 ID 正是 issue #463 的根因：短码与真实视频 ID 同名同形，
        # 一旦匹配就再也发现不了「没展开成功」。短链一律由 _resolve_short_url
        # 逐跳展开成规范长链后，再用这里的正则提取 ID。
        'bilibili': [
            r'bilibili\.com/video/(BV[a-zA-Z0-9]+)',  # BV号
            r'bilibili\.com/video/(av\d+)',  # AV号
        ],
        'douyin': [
            r'douyin\.com/(?:video|note)/(\d+)',  # 标准链接
            r'iesdouyin\.com/share/video/(\d+)',  # 短链展开后的移动端分享落地页
        ],
        'xiaoyuzhou': [
            r'xiaoyuzhoufm\.com/episode/([a-z0-9]+)',  # 小宇宙播客
        ],
        'apple_podcast': [
            r'podcasts\.apple\.com/\S*[?&]i=(\d+)',  # 剧集链接（?i=剧集ID）
            r'podcasts\.apple\.com/\S*?/id(\d+)',  # 节目链接（仅平台识别，下载器会要求剧集参数）
        ],
        'xiaohongshu': [
            r'xiaohongshu\.com/(?:explore|discovery/item|items)/(\w+)',  # 主域名
        ],
        'wechat_channels': [
            r'weixin\.qq\.com/sph/([A-Za-z0-9_-]+)',  # 微信视频号
        ],
        # X Space 回放：/i/spaces/<13位字母数字>（含 /peek 与 query）。
        # 必须排在 'twitter' 之前：两者互斥（Space 无 /status/ 路径），
        # 但先命中 Space 才能让 extract_platform 的正则遍历给出 twitter_space。
        'twitter_space': [
            r'(?:^|://|//|@|[\s])(?:[a-zA-Z0-9-]+\.)*(?:twitter\.com|x\.com)/i/spaces/([A-Za-z0-9]{13})(?![A-Za-z0-9])',  # X Space 回放
        ],
        'twitter': [
            r'(?:^|://|//|@|[\s])(?:[a-zA-Z0-9-]+\.)*(?:twitter\.com|x\.com)(?::\d+)?/[^/?#]+/status(?:es)?/(\d+)',  # X(Twitter) 推文/视频
        ],
    }

    # 需要网络逐跳展开的短链域名映射。youtu.be 故意不在这里：它的视频 ID
    # 就在路径里，纯字符串解析即可，不需要也不允许发任何 HTTP 请求。
    SHORT_URL_DOMAINS = {
        'b23.tv': 'bilibili',
        'v.douyin.com': 'douyin',
        'xhslink.com': 'xiaohongshu',
        'xhslink.cn': 'xiaohongshu',
    }

    def parse(self, url: str, timeout: int = 10) -> ParsedURL:
        """
        解析 URL，提取平台和视频 ID

        策略：
        1. 检测是否为需要网络展开的短链域名
        2. 短链逐跳展开，一旦能提取出规范 (platform, video_id) 立即停止
        3. 使用正则表达式提取 platform 和 video_id
        4. 返回 ParsedURL 对象

        Args:
            url: 要解析的 URL
            timeout: 短链每一跳的超时时间（秒），默认 10 秒

        Returns:
            ParsedURL: 解析结果

        Raises:
            ValueError: URL 格式无效
            ShortURLResolveError: 已知短链域名无法展开出规范视频 ID
        """
        if not url or not isinstance(url, str):
            raise ValueError("URL must be a non-empty string")

        original_url = url.strip()
        logger.info(f"开始解析 URL: {original_url}")

        # 步骤1: 已知短链域名逐跳展开到规范身份（youtu.be 不在此列：纯字符串解析）
        is_short_url = self._is_short_url(original_url)
        if _hostname(original_url) in self.SHORT_URL_DOMAINS:
            logger.info(f"检测到需网络展开的短链: {original_url}")
            normalized_url = self._resolve_short_url(original_url, timeout)
            logger.info(f"短链展开成功: {original_url} -> {normalized_url}")
        else:
            normalized_url = original_url

        # 步骤2: 正则匹配提取 platform 和 video_id
        platform, video_id = self._extract_platform_and_id(normalized_url)

        parsed_identity = urlparse(normalized_url)
        youtube_candidate = (
            (_hostname(normalized_url) == 'youtu.be' and parsed_identity.path not in ('', '/'))
            or (parsed_identity.path == '/watch' and 'v' in parse_qs(parsed_identity.query, keep_blank_values=True))
            or parsed_identity.path.startswith(('/shorts/', '/live/', '/embed/'))
        )
        if platform == 'generic' and _host_owned_by_platform(_hostname(normalized_url), 'youtube') and youtube_candidate:
            raise ValueError('Invalid YouTube video ID')

        # 步骤3: 如果是 generic 平台，生成哈希 ID
        if platform == 'generic':
            video_id = self._generate_hash_id(original_url)
            logger.info(f"无法识别平台，使用通用标识: platform={platform}, video_id={video_id}")
        else:
            logger.info(f"URL 解析成功: platform={platform}, video_id={video_id}")

        return ParsedURL(
            platform=platform,
            video_id=video_id,
            normalized_url=normalized_url,
            is_short_url=is_short_url,
            original_url=original_url
        )

    def _is_short_url(self, url: str) -> bool:
        """
        检测是否为已知的短链接域名

        Args:
            url: 要检测的 URL

        Returns:
            bool: 是否为短链接
        """
        host = _hostname(url)
        # youtu.be 是字符串可解析的短链形式：仍是短链，但不发网络请求。
        return host in self.SHORT_URL_DOMAINS or host == "youtu.be"

    def _resolve_short_url(self, url: str, timeout: int = 10) -> str:
        """手动逐跳展开已知短链，返回能提取出规范视频 ID 的 URL。

        与旧实现的区别（issue #463）：不跟随重定向（``allow_redirects=False``），
        每一跳自己拿 ``Location``、``urljoin`` 补全相对地址、校验 scheme 仅限
        http/https，并在**发起该跳请求之前**对该跳目标执行 ``validate_url_safe``
        事前 SSRF 校验。某一跳的目标只有在“主机名属于该平台自有域名”且能提取
        出规范 ``(platform, video_id)`` 时才算命中，此时立即返回，绝不再请求落地页。

        Args:
            url: 短链 URL
            timeout: 每一跳的请求超时时间（秒）

        Returns:
            str: 已能提取出规范视频 ID 的 URL

        Raises:
            ShortURLResolveError: 跳数超限、目标未通过 SSRF 校验、无 Location，
                或所有跳都取不到规范视频 ID
        """
        current = url
        session = _build_short_url_session()
        try:
            for hop in range(1, MAX_SHORT_URL_HOPS + 1):
                try:
                    location = self._fetch_redirect_location(session, current, timeout)
                except OutboundRequestRejected as exc:
                    raise ShortURLResolveError(
                        f"短链第 {hop} 跳目标未通过出站请求策略: {current} ({exc})"
                    ) from exc
                except requests.RequestException as exc:
                    # 瞬时错误已由 Session 上的 Retry 吸收过（total=2）；走到这里
                    # 就是重试预算耗尽，按受理边界的错误契约 fail-fast。
                    raise ShortURLResolveError(
                        f"短链第 {hop} 跳请求失败（重试已耗尽）: {current} ({exc})"
                    ) from exc
                target = urljoin(current, location)
                if urlparse(target).scheme.lower() not in ("http", "https"):
                    raise ShortURLResolveError(
                        f"短链第 {hop} 跳目标协议不受支持: {target}"
                    )
                # 下一跳在被请求之前先过出站策略；被拒绝即终止，不发请求。
                # validate_url_safe 保留为测试可替换的校验接缝，语义上仍是
                # 「先校验再发」，真正发请求的只有 managed_request。
                try:
                    validate_url_safe(target)
                except URLValidationError as exc:
                    raise ShortURLResolveError(
                        f"短链第 {hop} 跳目标未通过出站请求策略校验: {target} ({exc})"
                    ) from exc

                platform, video_id = self._extract_platform_and_id(target)
                if (
                    platform != 'generic'
                    and video_id
                    and _host_owned_by_platform(_hostname(target), platform)
                ):
                    logger.info(
                        f"短链第 {hop} 跳已提取规范身份: {current} -> {target} "
                        f"(platform={platform}, video_id={video_id})"
                    )
                    return target

                if platform != 'generic' and video_id:
                    # 路径/查询串里长得像平台链接不算数：非平台自有主机上提取到
                    # 的匹配不能当作真实视频身份，否则会把任务交给错误的视频。
                    logger.warning(
                        f"短链第 {hop} 跳落在非平台自有域名 "
                        f"{_hostname(target)}，不采信其平台路径: {target}"
                    )

                logger.info(f"短链第 {hop} 跳未提取到规范视频 ID，继续展开: {target}")
                current = target

            raise ShortURLResolveError(
                f"短链展开超过 {MAX_SHORT_URL_HOPS} 跳仍未提取到规范视频 ID: {url}"
            )
        finally:
            session.close()

    def _fetch_redirect_location(
        self, session: requests.Session, url: str, timeout: int
    ) -> str:
        """发一次不跟随重定向的请求，返回原始 ``Location`` 值。

        xhslink.* 直接走 ``GET + stream=True``（小红书对 HEAD 回登录墙，且需要
        移动端 UA）；其余短链先 HEAD，若 HEAD 不被支持（404/405）且没有
        ``Location``，在同跳回退一次 ``GET + stream=True`` 并立即 ``close()``。
        相对 ``Location`` 原样返回，由调用方 ``urljoin`` 并重新校验。
        """
        headers = short_url_headers(url)
        if any(_host_matches_suffix(_hostname(url), domain) for domain in _SHORT_URL_UA_DOMAINS):
            location = self._get_location(session, url, timeout, headers)
            if location:
                return location
            raise ShortURLResolveError(f"短链未返回跳转地址（GET）: {url}")

        response = session.head(
            url, allow_redirects=False, timeout=timeout, headers=headers
        )
        location = response.headers.get("Location")
        if location:
            return location

        if response.status_code in (404, 405):
            logger.debug(
                f"HEAD 未返回跳转 (status={response.status_code})，同跳回退 GET: {url}"
            )
            location = self._get_location(session, url, timeout, headers)
            if location:
                return location

        raise ShortURLResolveError(
            f"短链未返回跳转地址（HEAD status={response.status_code}）: {url}"
        )

    @staticmethod
    def _get_location(
        session: requests.Session, url: str, timeout: int, headers: Optional[dict]
    ) -> Optional[str]:
        """GET + stream=True + 不跟随重定向，只读 ``Location`` 后立即关闭响应。"""
        response = session.get(
            url, allow_redirects=False, stream=True, timeout=timeout, headers=headers
        )
        try:
            return response.headers.get("Location")
        finally:
            response.close()

    def _extract_platform_and_id(self, url: str) -> tuple[str, str]:
        """
        使用正则表达式提取 platform 和 video_id

        Args:
            url: 要提取的 URL（应该是长链接格式）

        Returns:
            tuple: (platform, video_id)，无法识别时返回 ('generic', '')
        """
        parsed = urlparse(url)
        host = _hostname(url)
        query = parse_qs(parsed.query)
        for platform, patterns in self.PATTERNS.items():
            if not _host_owned_by_platform(host, platform):
                continue
            identity_url = f"https://{host}{parsed.path}"
            if platform == "youtube" and parsed.path == "/watch":
                video_id = query.get("v", [""])[0]
                if re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
                    identity_url += f"?v={video_id}"
            elif platform == "apple_podcast":
                episode_id = query.get("i", [""])[0]
                if re.fullmatch(r"[0-9]+", episode_id):
                    identity_url += f"?i={episode_id}"
            for pattern in patterns:
                match = re.search(pattern, identity_url, re.IGNORECASE)
                if match and match.start() < len(f"https://{host}"):
                    video_id = match.group(1)
                    # 移除可能的片段标识符（#）
                    if '#' in video_id:
                        video_id = video_id.split('#')[0]
                    # 移除可能的查询参数（&）
                    if '&' in video_id:
                        video_id = video_id.split('&')[0]
                    if platform == 'bilibili' and video_id.startswith('BV'):
                        page = query.get('p', [''])[0]
                        if re.fullmatch(r'\d+', page) and int(page) > 1:
                            video_id += f"_p{int(page)}"
                    logger.debug(f"正则匹配成功: platform={platform}, pattern={pattern}, video_id={video_id}")
                    return platform, video_id

        # 未匹配到任何平台
        logger.debug(f"未匹配到任何已知平台: {url}")
        return 'generic', ''

    def _generate_hash_id(self, url: str) -> str:
        """
        为无法识别的 URL 生成哈希 ID

        Args:
            url: 原始 URL

        Returns:
            str: 16 位 MD5 哈希
        """
        hash_id = hashlib.md5(url.encode()).hexdigest()[:16]
        logger.debug(f"生成哈希 ID: {hash_id}")
        return hash_id

    def extract_platform(self, url: str) -> str:
        """
        仅提取平台名称（轻量级操作，不解析短链接）

        Args:
            url: 要检测的 URL

        Returns:
            str: 平台名称，无法识别时返回 'generic'
        """
        host = _hostname(url)
        platform, _video_id = self._extract_platform_and_id(url)
        if platform != 'generic':
            return platform

        owned = _platform_for_host(host)
        if owned in ('youtube', 'bilibili', 'douyin', 'xiaoyuzhou',
                     'apple_podcast', 'xiaohongshu', 'wechat_channels'):
            return owned
        if owned in ('twitter', 'twitter_space'):
            return 'twitter'

        return 'generic'


# 便捷函数（模块级）

def parse_url(url: str, timeout: int = 10) -> ParsedURL:
    """
    解析 URL 的便捷函数（无需创建 URLParser 实例）

    Args:
        url: 要解析的 URL
        timeout: 短链接解析超时时间（秒）

    Returns:
        ParsedURL: 解析结果
    """
    parser = URLParser()
    return parser.parse(url, timeout)


def extract_platform(url: str) -> str:
    """
    提取平台名称的便捷函数

    Args:
        url: 要检测的 URL

    Returns:
        str: 平台名称
    """
    parser = URLParser()
    return parser.extract_platform(url)


def normalize_share_url(url: str, platform: str) -> str:
    """Remove credentials and private components from share sources."""
    if not url:
        return url
    parsed = urlparse(url)
    if platform in ("generic", None):
        return urlunparse(parsed._replace(netloc=parsed.netloc.rsplit("@", 1)[-1], fragment=""))
    if platform == "download_source":
        platform = _platform_for_host(parsed.hostname or "") or "download_source"
    query = parse_qs(parsed.query)
    allowed = {"youtube": "v", "apple_podcast": "i", "bilibili": "p"}.get(platform)
    value = query.get(allowed, [""])[0] if allowed else ""
    if platform == "youtube" and parsed.path != "/watch":
        value = ""
    if allowed == "v" and not re.fullmatch(r"[A-Za-z0-9_-]{11}", value):
        value = ""
    if allowed in ("i", "p") and not re.fullmatch(r"[0-9]+", value):
        value = ""
    host = parsed.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    if parsed.port is not None:
        host += f":{parsed.port}"
    return urlunparse((parsed.scheme, host, parsed.path, "", urlencode({allowed: value}) if value else "", ""))
