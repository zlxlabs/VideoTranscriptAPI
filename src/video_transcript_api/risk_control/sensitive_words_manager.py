"""
敏感词库管理器

负责：
1. 从配置的URL列表下载敏感词库
2. 合并所有词库并去重
3. 仅在全部来源成功后原子发布快照（内存与磁盘同时换）
4. 部分来源失败或写盘失败时保留上一份完整快照

发布者唯一：同一缓存路径在进程内只有一个词库管理器实例与发布锁，
由 RuntimeContext（或独立 CLI）构造并由风控与检测器共享。若同一缓存路径
以新的来源配置重新初始化，则在持该路径发布锁下更新来源配置并重新发布，
保证内存快照与磁盘缓存原子同步。跨进程只有一个刷新者（API 服务进程）
是缓存文件不被并发替换的前提，其他进程只读缓存。
"""

import os
import stat
import tempfile
import threading
from contextlib import nullcontext

import requests
from typing import Dict, Optional, Set, Tuple
from ..utils.logging import setup_logger

logger = setup_logger("sensitive_words_manager")

_SNAPSHOT_MARK = "# vta-wordlist-snapshot 1"
_SNAPSHOT_SOURCE_PREFIX = "# source "
_DEFAULT_CACHE_FILE = "./data/risk_control/sensitive_words.txt"


def _configured_urls(config: dict) -> list:
    """配置里的词库来源清单。"""
    return list(config.get("sensitive_word_urls", []))


def _cache_identity(config: dict) -> str:
    """发布者身份的判据：缓存文件路径。"""
    return os.path.abspath(config.get("cache_file", _DEFAULT_CACHE_FILE))


def _default_file_mode() -> int:
    """按当前 umask 得到一个新建文件应有的权限（0o666 & ~umask）。

    读 umask 只能通过 os.umask 置换，所以进程 umask 会被短暂置 0 再还原；
    这只发生在新快照首次落盘、旧快照不存在时。
    """
    current_umask = os.umask(0)
    os.umask(current_umask)
    return 0o666 & ~current_umask


class _WordlistOwnerMeta(type):
    """按缓存路径保证进程内只有一个词库管理器实例。

    同一 cache_file 路径只保留一个发布者实例与一把发布锁。若同一路径以
    不同的来源配置重新初始化，则在持该实例发布锁下更新来源与缓存路径并
    清空待刷新词集，确保后续 load_words() 同步更新内存与磁盘快照。
    """

    _registry: Dict[str, Tuple["SensitiveWordsManager", list]] = {}
    _registry_lock = threading.Lock()

    def __call__(cls, config: dict):
        identity = _cache_identity(config)
        urls = _configured_urls(config)
        cache_file = config.get("cache_file", _DEFAULT_CACHE_FILE)
        with cls._registry_lock:
            owner = cls._registry.get(identity)
            if owner is not None:
                instance, owner_urls = owner
                if owner_urls != urls:
                    logger.warning(
                        "wordlist-manager-reused-with-other-sources "
                        f"path={identity} configured_sources={len(urls)} "
                        f"active_sources={len(owner_urls)}"
                    )
                    with getattr(instance, "_publish_lock", nullcontext()):
                        instance.urls = list(urls)
                        instance.cache_file = cache_file
                        instance.sensitive_words = set()
                        os.makedirs(
                            os.path.dirname(instance.cache_file), exist_ok=True
                        )
                    cls._registry[identity] = (instance, list(urls))
                return instance
            instance = super().__call__(config)
            cls._registry[identity] = (instance, list(urls))
            return instance


class SensitiveWordsManager(metaclass=_WordlistOwnerMeta):
    """敏感词库管理器"""

    def __init__(self, config: dict):
        """
        初始化敏感词库管理器

        Args:
            config: 风控配置字典
        """
        self.urls = _configured_urls(config)
        self.cache_file = config.get("cache_file", _DEFAULT_CACHE_FILE)
        self.sensitive_words: Set[str] = set()
        self._publish_lock = threading.Lock()

        # 确保缓存目录存在
        os.makedirs(os.path.dirname(self.cache_file), exist_ok=True)

    def load_words(self) -> Set[str]:
        """加载敏感词库（服务启动时调用）。

        全部必需来源都成功时才发布新快照：先原子写入缓存，成功后再替换内存。
        任一来源失败或写盘失败时保留上一份完整快照，并记录
        wordlist-refresh-incomplete。

        合法空词表：每个来源都成功且合并结果为空。这是一次完整发布，
        会用空快照替换上一份；因没有任何词可执行，风控不会报告为已启用。
        没有配置 URL 时不发布新快照，只读取已有缓存。

        Returns:
            当前生效的敏感词集合。不完整刷新且没有上一份快照时为空集。
        """
        with self._publish_lock:
            logger.info("Starting to load sensitive words from URLs...")

            if not self.urls:
                self._retain_previous_snapshot(refresh_failed=False)
                return self.sensitive_words

            refreshed = self._download_from_urls()
            if refreshed is None or not self._save_to_cache(refreshed):
                self._retain_previous_snapshot(refresh_failed=True)
                return self.sensitive_words

            self.sensitive_words = refreshed
            logger.info(
                "Published complete sensitive word snapshot "
                f"count={len(self.sensitive_words)} path={self.cache_file}"
            )
            return self.sensitive_words

    def get_words(self) -> Set[str]:
        """
        获取当前敏感词集合

        Returns:
            敏感词集合
        """
        return self.sensitive_words

    def _download_from_urls(self) -> Optional[Set[str]]:
        """从全部 URL 下载敏感词。

        Returns:
            全部来源都成功时返回合并后的词集（可以为空）。
            任一来源失败时返回 None，不交出残缺词表。
        """
        all_words: Set[str] = set()

        for url in self.urls:
            try:
                logger.info(f"Downloading sensitive words from: {url}")
                response = requests.get(url, timeout=30)
                response.raise_for_status()
                words = self._parse_words(response.text)
            except Exception as exc:
                # Reading or parsing this source failed. The type and message
                # stay visible; the partial set is not published.
                logger.warning(
                    "wordlist-refresh-incomplete source fetch failed "
                    f"url={url} error={type(exc).__name__}: {exc}"
                )
                return None

            all_words.update(words)
            logger.info(f"Successfully downloaded {len(words)} words from {url}")

        logger.info(
            "Fetched complete sensitive word snapshot "
            f"sources={len(self.urls)} words={len(all_words)}"
        )
        return all_words

    def _parse_words(self, content: str) -> Set[str]:
        """
        解析敏感词文本内容

        Args:
            content: 文本内容

        Returns:
            敏感词集合
        """
        words = set()

        for line in content.splitlines():
            word = line.strip()
            if word and not word.startswith("#"):  # 跳过空行和注释行
                # 转为小写存储（不区分大小写）
                words.add(word.lower())

        return words

    def _save_to_cache(self, words: Set[str]) -> bool:
        """把完整词表原子写入缓存。

        先写同目录临时文件，写完把临时文件权限对齐旧快照后用 os.replace
        替换正式文件。写入或替换失败时删掉临时文件，正式文件保持不变。

        Args:
            words: 敏感词集合

        Returns:
            是否已经替换正式缓存文件
        """
        directory = os.path.dirname(self.cache_file) or "."
        temporary_path = None
        try:
            os.makedirs(directory, exist_ok=True)
            handle = tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=directory,
                prefix=".wordlist-",
                suffix=".tmp",
                delete=False,
            )
            temporary_path = handle.name
            with handle:
                handle.write(self._snapshot_text(words))
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary_path, self._target_file_mode())
            os.replace(temporary_path, self.cache_file)
            temporary_path = None
        except OSError as exc:
            logger.warning(
                "wordlist-refresh-incomplete cache save failed "
                f"path={self.cache_file} error={type(exc).__name__}: {exc}"
            )
            if temporary_path is not None:
                try:
                    os.unlink(temporary_path)
                except FileNotFoundError:
                    pass
                except OSError as cleanup_error:
                    logger.warning(
                        "wordlist-refresh-incomplete temp cleanup failed "
                        f"path={temporary_path} error={type(cleanup_error).__name__}: {cleanup_error}"
                    )
            return False

        logger.info(
            f"Successfully saved {len(words)} words to cache: {self.cache_file}"
        )
        return True

    def _target_file_mode(self) -> int:
        """临时文件最终的权限：沿用旧快照权限，没有旧快照时按 umask 默认值。"""
        try:
            return stat.S_IMODE(os.stat(self.cache_file).st_mode)
        except FileNotFoundError:
            return _default_file_mode()

    def _retain_previous_snapshot(self, refresh_failed: bool) -> None:
        """刷新未发布时保留已经生效的完整快照。"""
        if self.sensitive_words:
            if refresh_failed:
                logger.warning(
                    "wordlist-refresh-incomplete retained previous snapshot "
                    f"count={len(self.sensitive_words)} path={self.cache_file}"
                )
            return

        cached = self._load_from_cache()
        if cached:
            self.sensitive_words = cached
            if refresh_failed:
                logger.warning(
                    "wordlist-refresh-incomplete retained cache snapshot "
                    f"count={len(cached)} path={self.cache_file}"
                )
            else:
                logger.info(
                    "Loaded sensitive words from cache "
                    f"count={len(cached)} path={self.cache_file}"
                )
            return

        self.sensitive_words = set()
        if refresh_failed:
            logger.warning(
                "wordlist-refresh-incomplete no complete snapshot "
                f"path={self.cache_file}"
            )
            return
        logger.warning(
            f"No sensitive word snapshot available path={self.cache_file}"
        )

    def _load_from_cache(self) -> Set[str]:
        """
        从本地缓存加载敏感词库

        Returns:
            敏感词集合，失败返回空集合
        """
        if not os.path.exists(self.cache_file):
            logger.warning(f"Cache file not found: {self.cache_file}")
            return set()

        try:
            with open(self.cache_file, "r", encoding="utf-8") as handle:
                lines = handle.read().splitlines()
        except (OSError, UnicodeError) as exc:
            logger.warning(
                "wordlist-refresh-incomplete cache read failed "
                f"path={self.cache_file} error={type(exc).__name__}: {exc}"
            )
            return set()

        if not lines or lines[0] != _SNAPSHOT_MARK:
            logger.warning(
                "wordlist-cache-unmarked ignored cache without integrity marker "
                f"path={self.cache_file}"
            )
            return set()

        # 快照自描述：记录的来源清单必须与当前配置一致，否则这份缓存
        # 对应的是另一套来源，不能当作完整快照。
        recorded_sources = {
            line[len(_SNAPSHOT_SOURCE_PREFIX):].strip()
            for line in lines[1:]
            if line.startswith(_SNAPSHOT_SOURCE_PREFIX)
        }
        if recorded_sources != set(self.urls):
            logger.warning(
                "wordlist-cache-unmarked ignored cache built from other sources "
                f"path={self.cache_file} recorded_sources={len(recorded_sources)} "
                f"configured_sources={len(self.urls)}"
            )
            return set()

        words = set()
        for line in lines[1:]:
            if not line.strip() or line.startswith("#"):
                continue
            words.add(line.strip().lower())

        logger.info(f"Successfully loaded {len(words)} words from cache: {self.cache_file}")
        return words

    def _snapshot_text(self, words: Set[str]) -> str:
        """把完整词表编成带版本和来源清单的快照文本。"""
        lines = [_SNAPSHOT_MARK]
        lines.extend(f"{_SNAPSHOT_SOURCE_PREFIX}{url}" for url in self.urls)
        lines.extend(sorted(words))
        return "\n".join(lines) + "\n"
