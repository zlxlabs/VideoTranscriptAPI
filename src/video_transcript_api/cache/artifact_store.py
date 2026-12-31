"""Transcript and LLM artifact persistence for :class:`CacheManager`."""

import datetime
import json
import os
import shutil
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Collection, Dict, Optional, Union

from ..errors import StorageReadError
from ..transcriber.segments import normalize_segments
from ..utils.logging import setup_logger
from .variant_isolation import (
    DOWNLOAD_SOURCE_NAMESPACE,
    CacheGenerationMismatch,
    require_cache_generation,
    resolve_media_storage_identity,
    resolve_variant_artifact_dir,
)

logger = setup_logger("cache_manager")


_OPTIONAL_CARD_FILENAME = "llm_share_card.json"
# Single source of truth for optional LLM artifacts a write action can declare.
_ACTION_OPTIONAL_FILES = {
    "llm_calibrated": "llm_calibrated.txt",
    "llm_summary": "llm_summary.txt",
    "llm_notes": "llm_notes.txt",
    "llm_status": "llm_status.json",
    "llm_processed": "llm_processed.json",
    "llm_chapters": "llm_chapters.json",
}
_JSON_OPTIONAL_FIELDS = frozenset({"llm_status", "llm_processed", "llm_chapters"})


class CacheGenerationMissingError(StorageReadError):
    """Generation directory itself was missing at initial stat/enumeration entry."""


class CacheGenerationCorruptError(StorageReadError):
    """Deterministic corruption in a cache generation (bad UTF-8/JSON/schema or missing primary transcript)."""

    def __init__(self, reason: str = ""):
        super().__init__(retryable=False)
        self.reason = reason

    def __str__(self) -> str:
        if self.reason:
            return f"{super().__str__()}: {self.reason}"
        return super().__str__()


class CachePrimaryTranscriptMissingError(CacheGenerationCorruptError):
    """A generation exists but its primary transcript is absent."""


def _load_artifact_values(
    entries: Dict[str, Path], *, include_optional_card: bool
) -> Dict[str, Any]:
    artifacts: Dict[str, Any] = {}
    for name in (
        "transcript_funasr.json", "transcript_capswriter.txt", "transcript_capswriter.json",
        "llm_calibrated.txt", "llm_summary.txt", "llm_notes.txt", "llm_status.json",
        "llm_processed.json", "llm_chapters.json", _OPTIONAL_CARD_FILENAME,
    ):
        if name not in entries:
            continue
        if name == _OPTIONAL_CARD_FILENAME and not include_optional_card:
            continue
        path = entries[name]
        key = path.stem
        raw = path.read_bytes()
        try:
            text = raw.decode("utf-8")
            data = json.loads(text) if path.suffix == ".json" else text
            if path.suffix == ".json" and not (
                isinstance(data, dict) or (key.startswith("transcript_") and isinstance(data, list))
            ):
                raise ValueError(f"Unexpected JSON document in {path}")
        except (UnicodeDecodeError, ValueError) as exc:
            raise CacheGenerationCorruptError(
                f"corrupt artifact {path.name}: {exc}"
            ) from exc
        if key == "transcript_funasr":
            artifacts.update(transcript_type="funasr", transcript_data=data, transcript_raw_text=text)
        elif name == "transcript_capswriter.txt":
            if "transcript_data" not in artifacts:
                artifacts.update(transcript_type="capswriter", transcript_data=text, transcript_raw_text=text)
        elif key != "transcript_capswriter":
            artifacts[key] = data
        if key in ("transcript_funasr", "transcript_capswriter") and isinstance(data, dict):
            meta = {
                field: data[field]
                for field in ("source", "subtitle_is_ai", "subtitle_lan", "subtitle_decision_reason", "audio_language")
                if field in data
            }
            meta["has_capswriter_signature"] = (
                key == "transcript_capswriter"
                and "task_id" in data
                and "file_name" in data
            )
            artifacts["transcript_meta"] = meta
        if key.startswith("transcript_") and path.suffix == ".json" and not artifacts.get("segments"):
            artifacts["segments"] = normalize_segments(data)
        if key == "llm_share_card":
            artifacts["share_card_mtime_ns"] = path.stat().st_mtime_ns
    return artifacts


def _read_artifact_snapshot(
    directory: Path, *, include_optional_card: bool = True,
    required_optional_fields: Collection[str] = (),
) -> Dict[str, Any]:
    # Enumerate once: an optional artifact is absent only if it wasn't listed.
    # Reading a listed file must raise even if it disappears before open().
    try:
        directory.stat()
        entries = {path.name: path for path in directory.iterdir()}
    except FileNotFoundError as exc:
        raise CacheGenerationMissingError(retryable=True) from exc
    artifacts = _load_artifact_values(
        entries, include_optional_card=include_optional_card
    )
    for field in required_optional_fields:
        if field not in _ACTION_OPTIONAL_FILES:
            raise ValueError(f"unknown required optional field: {field}")
        filename = _ACTION_OPTIONAL_FILES[field]
        if filename not in entries:
            continue
        value = artifacts.get(field)
        if field in _JSON_OPTIONAL_FIELDS:
            if not isinstance(value, dict):
                raise CacheGenerationCorruptError(
                    f"declared optional artifact omitted or mistyped: {filename}"
                )
        elif not isinstance(value, str):
            raise CacheGenerationCorruptError(
                f"declared optional artifact omitted or mistyped: {filename}"
            )
    return artifacts


class _ArtifactStoreMixin:

    def _get_file_path(self, platform: str, media_id: str, date: datetime.datetime = None) -> Path:
        """
        获取文件存储路径
        
        Args:
            platform: 平台名称
            media_id: 媒体ID
            date: 日期，默认为当前日期
            
        Returns:
            Path: 文件存储路径
        """
        if date is None:
            date = datetime.datetime.now()
            
        year = date.strftime("%Y")
        year_month = date.strftime("%Y%m")
        
        # 构建路径：cache_dir/platform/YYYY/YYYYMM/media_id
        file_path = self.cache_dir / platform / year / year_month / media_id
        return file_path

    def save_cache(self,
                   platform: str,
                   url: str,
                   media_id: str,
                   use_speaker_recognition: bool,
                   transcript_data: Any,
                   transcript_type: str,
                   title: str = "",
                   author: str = "",
                   description: str = "",
                   extra_json_data: Optional[Dict[str, Any]] = None,
                   download_url: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """
        保存缓存

        Args:
            platform: 平台名称
            url: 视频URL
            media_id: 媒体ID
            use_speaker_recognition: 是否使用说话人识别
            transcript_data: 转录数据
            transcript_type: 转录类型 (funasr/capswriter)
            title: 视频标题
            author: 作者
            description: 描述
            extra_json_data: 额外的JSON数据（用于CapsWriter的FunASR兼容格式）
            download_url: 独立下载地址（可选；提供时隔离到 download_source 命名空间）

        Returns:
            Dict: 包含缓存信息的字典
        """
        platform, media_id = resolve_media_storage_identity(
            platform, media_id, download_url=download_url
        )
        source_generation_error = False
        try:
            with self.media_lock(platform, media_id):
                base_path = self._get_file_path(platform, media_id)
                with self._get_cursor() as cursor:
                    cursor.execute(
                        "SELECT use_speaker_recognition, files_loc FROM video_cache "
                        "WHERE platform = ? AND media_id = ? "
                        "ORDER BY use_speaker_recognition DESC",
                        (platform, media_id),
                    )
                    cache_rows = cursor.fetchall()
                generation_root = base_path.parent / f".{base_path.name}.generations"
                source_row = next(
                    (row for row in cache_rows
                     if bool(row["use_speaker_recognition"]) == bool(use_speaker_recognition)),
                    None,
                )
                if not cache_rows:
                    if base_path.exists():
                        failed = self._cleanup_orphaned_artifact_files(base_path)
                        overwritten = {"transcript_funasr.json" if transcript_type == "funasr"
                                       else "transcript_capswriter.txt"}
                        if transcript_type != "funasr" and extra_json_data:
                            overwritten.add("transcript_capswriter.json")
                        conflicts = failed - overwritten
                        if conflicts:
                            logger.error(
                                f"孤儿残留产物清理失败且与本轮写入冲突，放弃保存: "
                                f"{platform}/{media_id}, 冲突文件: {sorted(conflicts)}"
                            )
                            return None

                old_file_path = (
                    self.cache_dir / Path(source_row["files_loc"])
                    if source_row is not None else None
                )
                quarantine_corrupt_old_path: Optional[Path] = None
                if old_file_path is not None:
                    try:
                        old_artifacts = _read_artifact_snapshot(
                            old_file_path, include_optional_card=False
                        )
                        if "transcript_data" not in old_artifacts:
                            raise CachePrimaryTranscriptMissingError(
                                f"Missing primary transcript in {old_file_path}"
                            )
                    except CacheGenerationMissingError:
                        logger.warning(
                            "cache-generation-dir-missing-recovering: "
                            "{}/{} missing_dir={}",
                            platform,
                            media_id,
                            old_file_path,
                        )
                        old_file_path = None
                    except CacheGenerationCorruptError as corrupt_exc:
                        logger.error(
                            "cache-generation-corrupt-recovering: "
                            "{}/{} corrupt_dir={} reason={}",
                            platform,
                            media_id,
                            old_file_path,
                            corrupt_exc,
                        )
                        quarantine_corrupt_old_path = old_file_path
                        old_file_path = None
                    except OSError:
                        source_generation_error = True
                        raise

                file_path = generation_root / uuid.uuid4().hex
                file_path.mkdir(parents=True)
                if transcript_type == "funasr":
                    transcript_file = file_path / "transcript_funasr.json"
                    self._atomic_write(
                        transcript_file,
                        lambda f: json.dump(transcript_data, f, ensure_ascii=False, indent=2),
                    )
                else:
                    transcript_file = file_path / "transcript_capswriter.txt"
                    self._atomic_write(transcript_file, lambda f: f.write(transcript_data))

                    # 如果提供了额外的JSON数据（CapsWriter的FunASR兼容格式），也保存
                    if extra_json_data:
                        json_file = file_path / "transcript_capswriter.json"
                        self._atomic_write(
                            json_file,
                            lambda f: json.dump(extra_json_data, f, ensure_ascii=False, indent=2),
                        )
                        logger.info(f"已保存 CapsWriter FunASR 兼容格式: {json_file}")

                # 计算相对路径（兼容 Windows 和 Linux）
                relative_path = file_path.relative_to(self.cache_dir)
                files_loc = relative_path.as_posix()  # 使用 POSIX 格式保证跨平台兼容

                if old_file_path and old_file_path.parent.name.endswith(".generations"):
                    os.utime(old_file_path)

                with self._get_cursor() as cursor:
                    cursor.execute('''
                        INSERT OR REPLACE INTO video_cache
                        (platform, url, title, author, description, media_id, use_speaker_recognition,
                         files_loc, lineage, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ''', (platform, url, title, author, description, media_id, use_speaker_recognition,
                          files_loc, files_loc))

                if quarantine_corrupt_old_path and quarantine_corrupt_old_path.parent.name == generation_root.name:
                    with self._get_cursor() as cursor:
                        cursor.execute(
                            "SELECT 1 FROM video_cache WHERE files_loc = ? LIMIT 1",
                            (source_row["files_loc"],),
                        )
                        still_referenced = cursor.fetchone() is not None
                    if not still_referenced:
                        quarantine_dir = (
                            base_path.parent
                            / f".{base_path.name}.corrupt"
                            / quarantine_corrupt_old_path.name
                        )
                        try:
                            quarantine_dir.parent.mkdir(parents=True, exist_ok=True)
                            shutil.move(
                                str(quarantine_corrupt_old_path), str(quarantine_dir)
                            )
                        except OSError as move_exc:
                            logger.error(
                                "cache-generation-corrupt-quarantine-failed: "
                                "{}/{} corrupt_dir={} quarantine_dir={} error={}",
                                platform,
                                media_id,
                                quarantine_corrupt_old_path,
                                quarantine_dir,
                                move_exc,
                            )
                            # DB row already points at the new generation. Keep the
                            # corrupt dir inside generation_root from the orphan sweep.
                            renamed = quarantine_corrupt_old_path.with_name(
                                ".corrupt-" + quarantine_corrupt_old_path.name
                            )
                            try:
                                quarantine_corrupt_old_path.rename(renamed)
                            except OSError:
                                try:
                                    (
                                        quarantine_corrupt_old_path / ".corrupt-preserved"
                                    ).write_text("", encoding="utf-8")
                                except OSError:
                                    pass

                logger.info(f"缓存保存成功: {platform}/{media_id}, 说话人识别: {use_speaker_recognition}")

                return {
                    "platform": platform,
                    "media_id": media_id,
                    "files_loc": files_loc,
                    "transcript_file": str(transcript_file)
                }

        except Exception as e:
            logger.error(f"保存缓存失败: {e}")
            if source_generation_error:
                raise
            return None

    def _cleanup_orphaned_artifact_files(self, file_path: Path) -> set:
        """删除 rmtree 失败残留目录里的已知产物文件（Z3，PR3 review
        hardening 本轮；K2，CI review 第 3 轮 major 补删除失败的冲突
        判定）。

        只应在调用方已经确认该 (platform, media_id) 当前没有任何存活的
        video_cache 行时调用（见 save_cache 的调用处判断）——这是 Y5
        修复后“目录存在但无行引用”唯一可能对应的场景：cleanup_old_cache
        严格先删 DB 行、后 rmtree，若 rmtree 失败，目录连同其中的旧产物
        原样残留，但确定性路径（platform/年月/media_id）会被同一
        (platform, media_id) 的后续请求复用，不清理就会造成新旧产物混用
        （get_cache 按固定优先级 transcript_funasr.json > transcript_
        capswriter.txt 读取，旧格式文件残留会持续掩盖新格式文件）。

        逐个 unlink 已知文件名（_KNOWN_ARTIFACT_FILENAMES），不整目录
        rmtree：目录本身接下来会被 save_cache 重新写入，没必要删除后
        再 mkdir；且 unlink 只影响已知的产物文件名，不会误删目录里可能
        存在的、与这份清单无关的其它文件。

        返回值变更（K2）：此前本方法返回 None，删除失败只记 warning、
        调用方无从得知具体哪些文件没删掉，只能把这次清理当成"尽力而为、
        不影响写入结果"。save_cache 现在需要这份信息做冲突判定——残留
        文件若恰好是 get_cache 读取时优先选中、或本轮不会覆盖的产物，
        继续写入新 video_cache 行会让读取器读到新旧混合的内容（如残留的
        旧 transcript_funasr.json 优先于本轮新写入的
        transcript_capswriter.txt 被读取器选中）。改为返回删除失败的
        文件名集合，调用方据此判断是否需要如实中止本次保存，不再是纯粹
        的尽力而为。

        Args:
            file_path: 目标目录（_get_file_path 算出的确定性路径）。

        Returns:
            set[str]: 删除失败的文件名集合（相对 file_path 的 basename，
            取自 _KNOWN_ARTIFACT_FILENAMES）；全部成功（或文件本就不
            存在）时为空集合。
        """
        failed_filenames = set()
        for filename in self._KNOWN_ARTIFACT_FILENAMES:
            stale_file = file_path / filename
            try:
                stale_file.unlink(missing_ok=True)
            except OSError as unlink_exc:
                logger.warning(
                    f"清理孤儿目录残留产物失败: "
                    f"{stale_file}: {unlink_exc}"
                )
                failed_filenames.add(filename)
        logger.info(
            f"孤儿目录残留产物清理完成: {file_path}，删除失败: "
            f"{failed_filenames or '无'}"
        )
        return failed_filenames

    def _read_cache_row(
        self, row: sqlite3.Row, *, include_optional_card: bool = True,
        required_optional_fields: Collection[str] = (),
    ) -> Dict[str, Any]:
        location = Path(row["files_loc"])
        if not location.parts or location.anchor or ".." in location.parts:
            raise ValueError("Invalid video_cache.files_loc")
        directory = self.cache_dir / location
        artifacts = _read_artifact_snapshot(
            directory, include_optional_card=include_optional_card,
            required_optional_fields=required_optional_fields,
        )
        if "transcript_data" not in artifacts:
            raise CachePrimaryTranscriptMissingError(
                f"Missing primary transcript in {directory}"
            )
        return {**dict(row), **artifacts, "file_path": str(directory)}

    def get_cache(self,
                  platform: str = None,
                  media_id: str = None,
                  url: str = None,
                  use_speaker_recognition: Optional[bool] = None,
                  exact_variant: bool = False,
                  download_url: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Read one cache row strictly; never delete rows or swallow failures.

        Returns ``None`` only when lookup parameters are absent or no row matches.
        Raises :class:`StorageReadError` on database, path, I/O, or JSON failures.
        """
        platform, media_id = resolve_media_storage_identity(
            platform, media_id, download_url=download_url
        )
        if platform and media_id:
            return self.get_cache_strict(
                platform,
                media_id,
                use_speaker_recognition=bool(use_speaker_recognition),
                exact_variant=exact_variant,
            )
        if not url:
            logger.warning("必须提供 platform+media_id 或 url")
            return None
        try:
            conditions = ["url = ? AND COALESCE(platform, '') NOT IN (?, ?)"]
            params = [url, "local_upload", DOWNLOAD_SOURCE_NAMESPACE]
            if exact_variant or bool(use_speaker_recognition):
                conditions.append("use_speaker_recognition = ?")
                params.append(int(bool(use_speaker_recognition)))
            with self._get_cursor() as cursor:
                query = (
                    f"SELECT * FROM video_cache WHERE {' AND '.join(conditions)} "
                    "ORDER BY use_speaker_recognition DESC, updated_at DESC LIMIT 1"
                )
                cursor.execute(query, params)
                row = cursor.fetchone()
                if not row:
                    return None
                cache_id = row["id"]
                lock_platform, lock_media_id = row["platform"], row["media_id"]

            with self.media_lock(lock_platform, lock_media_id):
                with self._get_cursor() as cursor:
                    cursor.execute("SELECT * FROM video_cache WHERE id = ?", (cache_id,))
                    row = cursor.fetchone()
                if not row:
                    return None
                cache_data = self._read_cache_row(row)
                logger.info(
                    f"缓存命中: {lock_platform}/{lock_media_id}, 说话人识别: "
                    f"{cache_data['use_speaker_recognition']}"
                )
                return cache_data
        except (CacheGenerationMissingError, CacheGenerationCorruptError):
            raise
        except Exception as exc:
            logger.error("STORAGE_READ_FAILED artifact url={}: {}", url, exc)
            raise StorageReadError(retryable=isinstance(exc, (OSError, sqlite3.Error))) from exc

    def get_cache_strict(
        self, platform: str, media_id: str, *, use_speaker_recognition: bool,
        exact_variant: bool = False, include_optional_card: bool = True,
        required_optional_fields: Collection[str] = (),
    ) -> Optional[Dict[str, Any]]:
        """Read one row and its artifact generation under the media lock; never repair it."""
        for field in required_optional_fields:
            if field not in _ACTION_OPTIONAL_FILES:
                raise ValueError(f"unknown required optional field: {field}")
        try:
            with self.media_lock(platform, media_id):
                with self._get_cursor() as cursor:
                    cursor.execute(
                        "SELECT * FROM video_cache WHERE platform = ? AND media_id = ? "
                        "AND (? = 0 OR use_speaker_recognition = ?) "
                        "ORDER BY use_speaker_recognition DESC, updated_at DESC LIMIT 1",
                        (platform, media_id, int(exact_variant or use_speaker_recognition), int(use_speaker_recognition)),
                    )
                    row = cursor.fetchone()
                if row is None:
                    return None
                return self._read_cache_row(
                    row, include_optional_card=include_optional_card,
                    required_optional_fields=required_optional_fields,
                )
        except (CacheGenerationMissingError, CacheGenerationCorruptError):
            raise
        except Exception as exc:
            logger.error("STORAGE_READ_FAILED artifact {}/{}: {}", platform, media_id, exc)
            raise StorageReadError(retryable=isinstance(exc, (OSError, sqlite3.Error))) from exc

    def _resolve_variant_artifact_dir(
        self, platform: str, media_id: str, use_speaker_recognition: bool, *,
        expected_files_loc: str,
    ) -> Optional[Path]:
        """Resolve the exact write variant and verify its generation."""
        return resolve_variant_artifact_dir(
            self, platform, media_id, use_speaker_recognition, expected_files_loc=expected_files_loc,
        )

    @contextmanager
    def stage_llm_publication(
        self, platform: str, media_id: str, use_speaker_recognition: bool, *,
        expected_files_loc: str,
    ):
        """Clone the current publication and expose the clone only on success."""
        with self.media_lock(platform, media_id):
            published = resolve_variant_artifact_dir(
                self, platform, media_id, use_speaker_recognition,
                expected_files_loc=expected_files_loc, caller="stage_llm_publication",
            )
            if published is None:
                raise FileNotFoundError(f"exact cache variant not found for {platform}/{media_id}")
            if not published.resolve().is_relative_to(self.cache_dir.resolve()):
                raise CacheGenerationMismatch(
                    f"CACHE-GENERATION-MISMATCH: cache_dir outside cache root: {published!r}"
                )
            root = published.parent
            if root.name != f".{media_id}.generations":
                root = published.with_name(f".{media_id}.generations")
            root.mkdir(parents=True, exist_ok=True)
            staged = root / uuid.uuid4().hex
            try:
                shutil.copytree(published, staged)
                yield staged
                # Start the grace period at retirement, not at the old publication's creation.
                os.utime(published)
                with self._get_cursor() as cursor:
                    cursor.execute(
                        "UPDATE video_cache SET files_loc = ?, updated_at = CURRENT_TIMESTAMP "
                        "WHERE platform = ? AND media_id = ? AND use_speaker_recognition = ?",
                        (staged.relative_to(self.cache_dir).as_posix(), platform, media_id,
                         int(bool(use_speaker_recognition))),
                    )
                    if cursor.rowcount != 1:
                        raise FileNotFoundError(f"exact cache variant not found for {platform}/{media_id}")
            except BaseException:
                try:
                    shutil.rmtree(staged)
                except FileNotFoundError:
                    pass
                except OSError:
                    logger.exception("Failed to clean up unpublished LLM generation: {}", staged)
                raise

    def _atomic_write(self, path: Path, write_fn) -> None:
        """原子写入：先写同目录下的临时文件，写完整后再 os.replace 原地
        替换目标路径；写入过程中任何异常都不会影响原有目标文件——目标
        路径从未被截断/打开写入，temp 文件即便写坏也从未被 rename 上去。

        本地 codex review 第 6 轮 G5：save_cache/save_llm_result 此前直接
        `open(path, "w")` 截断写——写到一半失败（磁盘满、进程被杀、
        json.dump 序列化中途抛错）会把原本完整的旧文件截断成半截或空
        文件，永久丢失已经产出的结果。复用 save_speaker_mapping 已经在用
        的同一套 tmp+os.replace 模式，抽成共享 helper 供文本/JSON 调用方
        复用——JSON 调用方直接把 json.dump(data, f, ...) 作为 write_fn
        传入，保留对文件对象直接写入的原有调用形态，不需要额外维护一份
        "先序列化成字符串再整体写入" 的变体。

        save_llm_status（llm_status.json）与 save_speaker_mapping
        （speaker_mapping.json）此前已经各自实现了等价的 tmp+os.replace
        原子写，本身没有 bug，这里不做无谓改动——保留它们原有实现，只把
        新 helper 用在这一轮真正需要修的裸截断写点上，避免无关改动扩大
        本次修复的影响面。

        Args:
            path: 目标文件最终路径
            write_fn: 接收一个已打开的文本文件对象、把内容写进去的可
                调用对象（如 `lambda f: f.write(text)` 或
                `lambda f: json.dump(data, f, ensure_ascii=False, indent=2)`）。

        Raises:
            Exception: write_fn 或 os.replace 失败时原样向上抛出，调用方
                自行决定如何处理（save_cache/save_llm_result 都已有外层
                try/except，异常会被捕获记录并转换成失败返回值）。临时
                文件在 finally 里无条件清理，不会在缓存目录里留下残留
                .tmp 文件。
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with open(temp_path, "w", encoding="utf-8") as f:
                write_fn(f)
            os.replace(temp_path, path)
        finally:
            temp_path.unlink(missing_ok=True)

    def save_llm_result(self,
                        platform: str,
                        media_id: str,
                        use_speaker_recognition: bool,
                        llm_type: str,
                        content: Union[str, Dict], *,
                        expected_files_loc: str) -> bool:
        """
        保存 LLM 处理结果

        Args:
            platform: 平台名称
            media_id: 媒体ID
            use_speaker_recognition: 是否使用了说话人识别
            llm_type: LLM 类型 (calibrated/summary/structured/chapters)
            content: LLM 处理后的内容
                - calibrated/summary: 纯文本字符串
                - structured: 结构化数据字典（自动添加 format_version）
                - chapters: 章节产物字典（format_version / source / chapters）
            expected_files_loc: 任务取得正文时对应的精确变体代次。

        Returns:
            bool: 是否保存成功
        """
        expected_files_loc = require_cache_generation(expected_files_loc, platform, media_id, caller="save_llm_result")
        try:
            with self.stage_llm_publication(
                platform, media_id, use_speaker_recognition, expected_files_loc=expected_files_loc,
            ) as file_path:
                self.write_llm_artifact(file_path, llm_type, content)
            return True
        except CacheGenerationMismatch as e:
            logger.error(str(e))
            raise
        except Exception as e:
            logger.error(f"保存 LLM 结果失败: {e}")
            return False

    def write_llm_artifact(
        self, file_path: Path, llm_type: str, content: Union[str, Dict],
    ) -> None:
        """Write one artifact into an unpublished generation."""
        if llm_type in {"calibrated", "summary", "notes"}:
            filename = {
                "calibrated": "llm_calibrated.txt",
                "summary": "llm_summary.txt",
                "notes": "llm_notes.txt",
            }[llm_type]
            self._atomic_write(file_path / filename, lambda f: f.write(content))
        elif llm_type == "structured":
            if not isinstance(content, dict):
                raise TypeError("structured artifact requires a dict")
            payload = {"format_version": "v3", **content}
            self._atomic_write(
                file_path / "llm_processed.json",
                lambda f: json.dump(payload, f, ensure_ascii=False, indent=2),
            )
        elif llm_type == "chapters":
            if not isinstance(content, dict):
                raise TypeError("chapters artifact requires a dict")
            payload = dict(content)
            payload.setdefault("format_version", "v1")
            self._atomic_write(
                file_path / "llm_chapters.json",
                lambda f: json.dump(payload, f, ensure_ascii=False, indent=2),
            )
        else:
            raise ValueError(f"unknown LLM artifact type: {llm_type}")

    def save_llm_status(
        self,
        platform: str,
        media_id: str,
        use_speaker_recognition: bool,
        calibration_status: Optional[str] = None,
        calibration_stats: Optional[Dict[str, Any]] = None,
        summary_status: Optional[str] = None,
        chapters_status: Optional[str] = None,
        notes_status: Optional[str] = None,
        artifact_provenance: Optional[Dict[str, Any]] = None,
        chapters_error: Optional[str] = None,
        clear_fields: Optional[Collection[str]] = None,
        *,
        expected_files_loc: str,
    ) -> Dict[str, Any]:
        """Publish a status-only update for an exact variant."""
        expected_files_loc = require_cache_generation(
            expected_files_loc, platform, media_id, caller="save_llm_status",
        )
        with self.stage_llm_publication(
            platform, media_id, use_speaker_recognition, expected_files_loc=expected_files_loc,
        ) as file_path:
            return self.write_llm_status(file_path, {
                "calibration_status": calibration_status,
                "calibration_stats": calibration_stats,
                "summary_status": summary_status,
                "chapters_status": chapters_status,
                "chapters_error": chapters_error,
                "notes_status": notes_status,
                "artifact_provenance": artifact_provenance,
            }, clear_fields=clear_fields)

    def write_llm_status(
        self, file_path: Path, updates: Dict[str, Any], *,
        clear_fields: Optional[Collection[str]] = None,
    ) -> Dict[str, Any]:
        """Merge explicit changes into the cloned status, keeping unknown keys."""
        status_file = file_path / "llm_status.json"
        try:
            with status_file.open(encoding="utf-8") as f:
                existing = json.load(f)
            if not isinstance(existing, dict):
                raise ValueError(f"llm_status.json must be a JSON object: {status_file}")
        except FileNotFoundError:
            existing = {}
        except (OSError, ValueError) as exc:
            logger.error("STORAGE_READ_FAILED write_llm_status {}: {}", status_file, exc)
            raise StorageReadError(retryable=isinstance(exc, OSError)) from exc

        existing.update({key: value for key, value in updates.items() if value is not None})
        if updates.get("chapters_status") in ("generated", "skipped_short", "skipped_no_timeline", "disabled"):
            existing.pop("chapters_error", None)
        if updates.get("artifact_provenance") == {}:
            existing.pop("artifact_provenance", None)
        for field in clear_fields or ():
            existing.pop(field, None)
        existing["updated_at"] = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        self._atomic_write(status_file, lambda f: json.dump(existing, f, ensure_ascii=False, indent=2))
        return existing
