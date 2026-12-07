from .bilibili import BilibiliDownloader
from .youtube import YoutubeDownloader
from .xiaoyuzhou import XiaoyuzhouDownloader
from .apple_podcast import ApplePodcastDownloader
from .generic import GenericDownloader
from .media_resolver import MediaResolverDownloader
from ..utils.logging import setup_logger

# 创建日志记录器
logger = setup_logger("downloader_factory")


def create_downloader(url):
    """
    根据URL创建对应的下载器

    参数:
        url: 视频URL

    返回:
        BaseDownloader的子类实例，通用下载器作为兜底

    路由说明:
        抖音/小红书/微信视频号/X(Twitter) 统一由 MediaResolverDownloader 承接，
        排在首位（顺序即优先级，取第一个 can_handle=True）；其余平台
        （B站/YouTube/小宇宙/Apple Podcast）不受影响。
        旧的直连抖音/小红书下载器与双轨开关 downloaders.use_media_resolver 已退役；
        旧配置里残留的该字段不再被读取，等同静默忽略。
    """
    # 平台特定的下载器（顺序即优先级，取第一个 can_handle=True）
    platform_downloaders = [
        MediaResolverDownloader(),
        BilibiliDownloader(),
        YoutubeDownloader(),
        XiaoyuzhouDownloader(),
        ApplePodcastDownloader(),
    ]

    # 先尝试平台特定的下载器
    for downloader in platform_downloaders:
        if downloader.can_handle(url):
            logger.info(f"为URL创建下载器: {url}, 类型: {downloader.__class__.__name__}")
            return downloader

    # 如果没有匹配的平台下载器，使用通用下载器作为兜底
    logger.info(f"使用通用下载器处理URL: {url}")
    return GenericDownloader()
