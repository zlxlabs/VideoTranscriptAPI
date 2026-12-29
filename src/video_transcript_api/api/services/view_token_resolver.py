"""View-token business logic coordinated through an existing CacheManager."""

import datetime
import hashlib
import json
import os
import sqlite3
from typing import TYPE_CHECKING, Any, Callable, Collection, Dict, Optional

from ..context import get_config
from ...cache.artifact_store import (
    CacheGenerationCorruptError,
    _ACTION_OPTIONAL_FILES,
    _JSON_OPTIONAL_FIELDS,
)
from ...cache.variant_isolation import resolve_media_storage_identity
from ...errors import StorageReadError
from ...i18n import t
from ...transcriber.segments import normalize_segments
from ...utils.llm_status import (
    CALIBRATION_GENERATION_KEY,
    CalibrationStatus,
    LayerValidity,
    NotesStatus,
    SummaryStatus,
    artifact_layer_source_matches,
    artifact_layer_validity,
)
from ...utils.logging import setup_logger
from ...utils.url_parser import normalize_share_url

if TYPE_CHECKING:
    from ...cache.cache_manager import CacheManager


logger = setup_logger("view_token_resolver")
UPLOAD_DISABLED = "UPLOAD_DISABLED"

#: 瞬时阶段：经同一入口计时发布，但页面上不单独成步，归入"准备"。
#: 其余发布名按 web.processing.stage.<name> 查词表，无词表条目的新阶段
#: 直接以内部名上页。
_TRANSIENT_STAGES = ("url_parse", "cache_check", "metadata")


def _stage_display_name(stage: str) -> str:
    """Map a published stage name to its display text.

    Stages without a catalog entry (new stages added later via the same
    entry) surface under their internal name so they still appear on the
    page without any presentation-layer change.
    """
    if stage in _TRANSIENT_STAGES:
        return t("web.processing.stage.preparing")
    try:
        return t(f"web.processing.stage.{stage}")
    except KeyError:
        return stage


def _format_elapsed_text(elapsed_ms: Any) -> str:
    """Render a duration in milliseconds with the configured language."""
    if not isinstance(elapsed_ms, (int, float)) or isinstance(elapsed_ms, bool):
        return ""
    total_seconds = max(0, int(round(elapsed_ms / 1000)))
    if total_seconds < 60:
        return t("web.processing.duration.seconds", seconds=total_seconds)
    if total_seconds < 3600:
        minutes, seconds = divmod(total_seconds, 60)
        return t(
            "web.processing.duration.minutes", minutes=minutes, seconds=seconds
        )
    hours, remainder = divmod(total_seconds, 3600)
    minutes = remainder // 60
    return t("web.processing.duration.hours", hours=hours, minutes=minutes)


def _running_stage_elapsed_text(progress: Dict[str, Any]) -> str:
    """Elapsed time of the running stage, computed at render time."""
    started_at = progress.get("started_at")
    if not isinstance(started_at, str) or not started_at:
        return ""
    try:
        started = datetime.datetime.fromisoformat(started_at)
    except ValueError:
        return ""
    now = datetime.datetime.now(datetime.timezone.utc)
    if started.tzinfo is None:
        started = started.replace(tzinfo=datetime.timezone.utc)
    elapsed_ms = (now - started).total_seconds() * 1000
    return _format_elapsed_text(elapsed_ms)


def _parse_progress_document(raw: Any) -> Optional[Dict[str, Any]]:
    """Parse the raw ``task_status.progress`` TEXT into a dict.

    Mirrors CacheManager.get_task_by_id's tolerance: malformed or non-object
    payloads degrade to None instead of breaking the view.
    """
    if raw is None or isinstance(raw, dict):
        return raw if isinstance(raw, dict) else None
    if not isinstance(raw, str):
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        logger.warning("Invalid progress JSON on task row for view rendering")
        return None
    return parsed if isinstance(parsed, dict) else None


def build_stage_progress_display(
    progress: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Build the display-ready payload rendered by ``processing.html``.

    All strings are pre-rendered through the i18n catalog so the template
    and the browser fixture only deal with final text.
    """
    if not isinstance(progress, dict):
        return None
    stage = progress.get("stage")
    if not isinstance(stage, str) or not stage:
        return None

    label = _stage_display_name(stage)
    elapsed_text = (
        _running_stage_elapsed_text(progress)
        if progress.get("stage_state") == "running"
        else ""
    )
    if elapsed_text:
        current_line = t(
            "web.processing.progress.current", stage=label, elapsed=elapsed_text
        )
    else:
        current_line = t("web.processing.progress.current_plain", stage=label)

    completed_items = []
    stages = progress.get("stages")
    if isinstance(stages, list):
        transient_elapsed_ms = None
        for record in stages:
            if (
                not isinstance(record, dict)
                or record.get("stage") not in _TRANSIENT_STAGES
            ):
                continue
            elapsed_ms = record.get("elapsed_ms")
            if not isinstance(elapsed_ms, (int, float)) or isinstance(
                elapsed_ms, bool
            ):
                continue
            transient_elapsed_ms = (transient_elapsed_ms or 0) + elapsed_ms

        preparing_added = False
        for record in stages:
            if not isinstance(record, dict):
                continue
            record_stage = record.get("stage")
            if not isinstance(record_stage, str) or not record_stage:
                continue
            if record_stage in _TRANSIENT_STAGES:
                if preparing_added:
                    continue
                preparing_added = True
                elapsed_ms = transient_elapsed_ms
            else:
                elapsed_ms = record.get("elapsed_ms")
            completed_items.append(
                t(
                    "web.processing.progress.completed_item",
                    stage=_stage_display_name(record_stage),
                    elapsed=_format_elapsed_text(elapsed_ms),
                )
            )

    notes_line = None
    done = progress.get("done")
    total = progress.get("total")
    if (
        isinstance(done, int)
        and not isinstance(done, bool)
        and isinstance(total, int)
        and not isinstance(total, bool)
    ):
        notes_line = t(
            "web.processing.progress.notes_detail", done=done, total=total
        )

    return {
        "current_line": current_line,
        "notes_line": notes_line,
        "completed_header": t("web.processing.progress.completed_header"),
        "completed_items": completed_items,
    }


def resolve_transcript_provenance(
    snapshot: Dict[str, Any],
    platform: Optional[str],
    use_speaker_recognition: Any,
) -> Optional[str]:
    """Map generation transcript sidecar facts to a user-facing provenance code."""
    if not isinstance(snapshot, dict):
        return None
    raw_meta = snapshot.get("transcript_meta")
    meta = raw_meta if isinstance(raw_meta, dict) else {}
    source = meta.get("source")
    if source in ("bilibili_wbi", "bilibili_subtitle"):
        return (
            "bilibili_ai_subtitle"
            if meta.get("subtitle_is_ai") is True
            else "bilibili_subtitle"
        )
    if source == "youtube_subtitle":
        return "youtube_subtitle"
    if source == "asr_capswriter":
        return "asr"
    if source == "asr_funasr":
        return "asr_speaker"
    if "source" in meta:
        return None

    transcript_type = snapshot.get("transcript_type")
    if transcript_type == "funasr" or use_speaker_recognition is True:
        return "asr_speaker"
    if meta.get("has_capswriter_signature") is True:
        return "asr"
    if platform == "local_upload":
        return "asr"
    return None


class ViewTokenResolver:
    """Resolve view-token data without owning cache connections or state."""

    def __init__(
        self,
        cache_manager: "CacheManager",
        *,
        plain_structured_enabled: Optional[bool] = None,
    ):
        """Use the application's existing CacheManager instance."""
        self._cache_manager = cache_manager
        self._plain_structured_enabled = plain_structured_enabled

    def _resolve_task_cache(
        self, read_cache: Callable[..., Optional[Dict[str, Any]]], platform: str,
        media_id: str, use_speaker_recognition: Any, *, exact_only: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Resolve a task's own cache variant before legacy read-side reuse."""
        variant = bool(use_speaker_recognition)
        cache_data = read_cache(
            platform=platform,
            media_id=media_id,
            use_speaker_recognition=variant,
            exact_variant=True,
        )
        if cache_data is None and not variant and not exact_only:
            return read_cache(
                platform=platform,
                media_id=media_id,
                use_speaker_recognition=False,
            )
        return cache_data

    def _lookup_task_info(self, view_token: str) -> Optional[Dict[str, Any]]:
        """Resolve task metadata for either an upload_ token or a regular view token."""
        if view_token.startswith("upload_"):
            try:
                return self._local_upload_task_info(view_token)
            except (OSError, sqlite3.Error) as exc:
                logger.error("STORAGE_READ_FAILED local upload lookup: {}", exc)
                raise StorageReadError(retryable=True) from exc
        return self._cache_manager.get_task_by_view_token(view_token)

    def _resolve_cache_for_task(
        self, task_info: Dict[str, Any], *, exact_only: bool = False,
        read_cache: Optional[Callable[..., Optional[Dict[str, Any]]]] = None,
        preserve_unusable: bool = False,
    ) -> tuple[Optional[str], Optional[str], Optional[Dict[str, Any]]]:
        """Resolve storage identity and look up cache with legacy generic fallback.

        ``preserve_unusable`` keeps an exact row whose transcript the route
        itself must reject. View reads still drop that row.
        """
        raw_platform, raw_media_id = task_info.get("platform"), task_info.get("media_id")
        platform, media_id = resolve_media_storage_identity(
            raw_platform, raw_media_id, download_url=task_info.get("download_url")
        )
        if not platform or not media_id:
            return platform, media_id, None

        if read_cache is None:
            read_cache = self._cache_manager.get_cache
        use_speaker = task_info.get("use_speaker_recognition", False)
        cache_data = self._resolve_task_cache(read_cache, platform, media_id, use_speaker, exact_only=exact_only)
        if (
            exact_only
            and not preserve_unusable
            and cache_data is not None
            and not self._cache_has_usable_payload(cache_data)
        ):
            cache_data = None
        # Only historical generic rows with an explicit non-empty media_id and
        # matching source URL may fall back to legacy ("generic", raw_media_id).
        if (
            cache_data is None
            and raw_platform == "generic"
            and raw_media_id
            and (platform, media_id) != ("generic", raw_media_id)
        ):
            fallback = self._resolve_task_cache(read_cache, "generic", raw_media_id, use_speaker, exact_only=exact_only)
            if fallback is not None:
                cache_url = str(fallback.get("url") or "").strip()
                task_url = str(task_info.get("url") or "").strip()
                if not cache_url or not task_url or cache_url != task_url:
                    logger.warning(
                        "legacy-generic-download-url-view-url-mismatch: "
                        f"task_id={task_info.get('task_id')} raw_media_id={raw_media_id}"
                    )
                    return platform, media_id, None
                if (
                    exact_only
                    and not preserve_unusable
                    and not self._cache_has_usable_payload(fallback)
                ):
                    return platform, media_id, None
                logger.info(
                    "legacy-generic-download-url-view-fallback: "
                    f"task_id={task_info.get('task_id')} raw_media_id={raw_media_id} storage_media_id={media_id}"
                )
                return "generic", raw_media_id, fallback
        return platform, media_id, cache_data

    def _resolve_summary_state(
        self, task_info: Dict[str, Any], cache_data: Dict[str, Any]
    ) -> tuple:
        """Present the current cache state; old task rows are only a legacy hint."""
        llm_status = cache_data.get("llm_status") or {}
        raw_summary = self._first_usable_text(cache_data.get("llm_summary"))
        summary_status = llm_status.get("summary_status") or task_info.get("summary_status")
        if not summary_status and raw_summary is not None:
            summary_status = SummaryStatus.GENERATED
        if not summary_status:
            return SummaryStatus.SKIPPED_SHORT, None
        if summary_status != SummaryStatus.GENERATED:
            return summary_status, None
        # Legacy status inference is presentation-only, never a regeneration hit.
        snapshot = {**cache_data, "llm_status": {**llm_status, "summary_status": summary_status}}
        if artifact_layer_validity(
            snapshot, layer="summary", require_generation_language=False,
        ) is LayerValidity.SATISFIED:
            return summary_status, raw_summary
        return None, None

    def _resolve_notes_state(
        self, cache_data: Dict[str, Any]
    ) -> tuple[Optional[str], Optional[str]]:
        llm_status = cache_data.get("llm_status") or {}
        notes_status = llm_status.get("notes_status")
        if notes_status != NotesStatus.GENERATED:
            return notes_status, None
        if artifact_layer_validity(
            cache_data, layer="notes", require_generation_language=False,
        ) is LayerValidity.SATISFIED:
            return notes_status, cache_data["llm_notes"]
        return None, None

    @staticmethod
    def _first_usable_text(*candidates: Any) -> Optional[str]:
        """Return the first string that is non-empty after strip."""
        for value in candidates:
            if isinstance(value, str) and value.strip():
                return value
        return None

    def _plain_structured_allowed(self) -> bool:
        """Honor llm.structured_calibration_for_plain for plain_structured artifacts."""
        if self._plain_structured_enabled is not None:
            return self._plain_structured_enabled
        try:
            llm_cfg = (get_config() or {}).get("llm") or {}
            return bool(llm_cfg.get("structured_calibration_for_plain", True))
        except Exception as exc:
            logger.warning(f"Failed to read llm.structured_calibration_for_plain: {exc}")
            return False

    def _structured_transcript(
        self, cache_data: Dict[str, Any]
    ) -> tuple[Optional[str], Optional[Dict[str, Any]], list[tuple[Optional[str], str]]]:
        """Return flattened text, structured payload, and (speaker, text) entries."""
        processed = cache_data.get("llm_processed")
        if not isinstance(processed, dict):
            return None, None, []
        if (
            processed.get("mode") == "plain_structured"
            and not self._plain_structured_allowed()
        ):
            logger.info(
                "plain_structured artifact gated off by llm.structured_calibration_for_plain"
            )
            return None, None, []
        dialogs = processed.get("dialogs")
        if not isinstance(dialogs, list):
            return None, None, []
        overrides = processed.get("segment_overrides")
        segment_overrides = overrides if isinstance(overrides, dict) else {}
        lines: list[str] = []
        entries: list[tuple[Optional[str], str]] = []
        for dialog in dialogs:
            if not isinstance(dialog, dict):
                continue
            text = self._first_usable_text(dialog.get("text"), dialog.get("content"))
            if text is None:
                continue
            segment_id = dialog.get("segment_id")
            override = segment_overrides.get(segment_id) if segment_id else None
            override_name = override.get("name") if isinstance(override, dict) else None
            raw_speaker = self._first_usable_text(dialog.get("speaker"))
            display_speaker = self._first_usable_text(override_name, raw_speaker)
            lines.append(f"{display_speaker}: {text}" if display_speaker else text)
            entries.append((raw_speaker, text))
        flattened = "\n".join(lines) or None
        return (flattened, processed, entries) if flattened is not None else (None, None, [])

    @staticmethod
    def _calibration_provenance_record(llm_status: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Extract artifact_provenance.layers.calibration when schema-valid."""
        provenance = llm_status.get("artifact_provenance")
        if not isinstance(provenance, dict) or provenance.get("schema_version") != "artifact-provenance-v1":
            return None
        layers = provenance.get("layers")
        record = layers.get("calibration") if isinstance(layers, dict) else None
        return record if isinstance(record, dict) else None

    @staticmethod
    def _matches_speaker_refreshed_text(texts: list[str], calibrated: str) -> bool:
        """True when calibrated equals '<single-line speaker>：<text>' per dialog."""
        pos = 0
        last_idx = len(texts) - 1
        for index, text in enumerate(texts):
            needle = f"：{text}{'' if index == last_idx else chr(10) * 2}"
            line_end = calibrated.find("\n", pos)
            limit = len(calibrated) if line_end == -1 else line_end
            matched_pos = -1
            search_from = pos
            while search_from < limit:
                colon_pos = calibrated.find("：", search_from, limit)
                if colon_pos == -1:
                    break
                if calibrated.startswith(needle, colon_pos):
                    next_pos = colon_pos + len(needle)
                    if index < last_idx or next_pos == len(calibrated):
                        matched_pos = next_pos
                        break
                search_from = colon_pos + 1
            if matched_pos == -1:
                return False
            pos = matched_pos
        return pos == len(calibrated)

    def _dialogs_match_calibrated_text(
        self,
        processed: Dict[str, Any],
        entries: list[tuple[Optional[str], str]],
        calibrated: str,
        *,
        allow_speaker_refresh: bool,
        allow_legacy_unlabeled: bool,
    ) -> bool:
        """Verify llm_processed.json dialogs align with llm_calibrated.txt."""
        normalized = calibrated.strip()
        is_plain = processed.get("mode") == "plain_structured"
        has_speakers = any(speaker is not None for speaker, _ in entries)
        texts = [text for _, text in entries]

        if is_plain or not has_speakers or allow_legacy_unlabeled:
            if normalized == "\n\n".join(texts).strip():
                return True
        if has_speakers and not is_plain:
            speaker_joined = "\n\n".join(f"{s or ''}：{txt}" for s, txt in entries).strip()
            flattened = "\n".join(f"{s}: {txt}" if s else txt for s, txt in entries).strip()
            if normalized in (speaker_joined, flattened):
                return True
            if allow_speaker_refresh and (
                self._matches_speaker_refreshed_text(texts, calibrated)
                or self._matches_speaker_refreshed_text(texts, calibrated.rstrip("\r\n"))
            ):
                return True
        return False

    def _structured_matches_calibrated(
        self,
        cache_data: Dict[str, Any],
        processed: Dict[str, Any],
        entries: list[tuple[Optional[str], str]],
        calibrated: str,
    ) -> bool:
        """True only when llm_processed.json is proven same-generation as llm_calibrated.txt."""
        raw_status = cache_data.get("llm_status")
        llm_status = raw_status if isinstance(raw_status, dict) else {}

        cal_record = self._calibration_provenance_record(llm_status)
        expected_sha = cal_record.get("output_sha256") if cal_record else None
        if isinstance(expected_sha, str) and expected_sha:
            if hashlib.sha256(calibrated.encode("utf-8")).hexdigest() != expected_sha:
                return False

        raw_status_gen = llm_status.get(CALIBRATION_GENERATION_KEY)
        raw_processed_gen = processed.get(CALIBRATION_GENERATION_KEY)
        status_gen = (
            raw_status_gen.strip()
            if isinstance(raw_status_gen, str) and raw_status_gen.strip()
            else None
        )
        processed_gen = (
            raw_processed_gen.strip()
            if isinstance(raw_processed_gen, str) and raw_processed_gen.strip()
            else None
        )
        if status_gen is not None or processed_gen is not None:
            return status_gen is not None and status_gen == processed_gen

        status_stats = llm_status.get("calibration_stats")
        processed_stats = processed.get("calibration_stats")
        has_status_stats = isinstance(status_stats, dict) and bool(status_stats)
        has_processed_stats = isinstance(processed_stats, dict) and bool(processed_stats)
        status_generation_matched = False

        if has_status_stats:
            if "total_chunks" not in status_stats:
                return False
            if has_processed_stats:
                if status_stats != processed_stats:
                    return False
                status_generation_matched = True
        elif cal_record is not None and has_processed_stats:
            return False

        status_cal = llm_status.get("calibration_status")
        processed_cal = processed_stats.get("calibration_status") if has_processed_stats else None
        if (
            status_cal
            and processed_cal
            and status_cal != CalibrationStatus.PENDING
            and status_cal != processed_cal
        ):
            return False

        has_cal_meta = bool(cal_record or has_status_stats or status_cal or has_processed_stats)
        return self._dialogs_match_calibrated_text(
            processed,
            entries,
            calibrated,
            allow_speaker_refresh=status_generation_matched,
            allow_legacy_unlabeled=not has_cal_meta,
        )

    def _select_transcript_source(
        self, cache_data: Dict[str, Any]
    ) -> tuple[Optional[str], Optional[str], Optional[Dict[str, Any]]]:
        """Select one canonical body source for view and exports.

        Structured dialogs take precedence over calibrated text only when
        existing provenance / llm_status generation metadata and dialog text
        prove both artifacts belong to the same calibration generation;
        otherwise calibrated text wins so stale llm_processed.json cannot
        silently overwrite a newer calibration round.
        """
        if artifact_layer_source_matches(cache_data, layer="calibration"):
            calibrated = self._first_usable_text(cache_data.get("llm_calibrated"))
            structured_text, structured_payload, entries = self._structured_transcript(cache_data)
            if (
                structured_text is not None and structured_payload is not None
                and artifact_layer_source_matches(cache_data, layer="calibration", structured=True)
            ):
                if calibrated is None or self._structured_matches_calibrated(
                    cache_data, structured_payload, entries, calibrated
                ):
                    return "structured", structured_text, structured_payload
                logger.warning(
                    "Skipping stale or unproven llm_processed.json; "
                    "using llm_calibrated.txt"
                )
            if calibrated is not None:
                return "calibrated", calibrated, None

        original = self._first_usable_text(cache_data.get("transcript_data"))
        if original is not None:
            return "original", original, None

        transcript_data = cache_data.get("transcript_data")
        if isinstance(transcript_data, (list, dict)):
            segments = normalize_segments(transcript_data)
            if segments:
                return "original", "\n".join(seg["text"] for seg in segments), None

        return None, None, None

    def _cache_has_usable_payload(self, cache_data: Dict[str, Any]) -> bool:
        """True when cache holds an allowed, non-empty transcript body.

        File existence is not enough: a directory may contain only
        key_info.json, and a gated plain_structured artifact does not count.
        """
        _, transcript, _ = self._select_transcript_source(cache_data)
        return transcript is not None

    def _assemble_content_view(
        self,
        task_info: Dict[str, Any],
        cache_data: Dict[str, Any],
        display_url: str,
        *,
        status: str,
    ) -> Dict[str, Any]:
        """Assemble the transcript-page payload shared by success and interrupted.

        Interrupted is a presentation status: the task row stays failed, but
        usable cache text is shown instead of the failure page. Both statuses
        read the transcript body through the same canonical source selection, so
        view rendering and all exports consume one authoritative body.
        """
        summary_state, summary = self._resolve_summary_state(task_info, cache_data)
        if status == "interrupted" and summary_state == SummaryStatus.SKIPPED_SHORT:
            llm_status = cache_data.get("llm_status") or {}
            if (
                not task_info.get("summary_status")
                and not llm_status.get("summary_status")
                and not cache_data.get("llm_summary")
            ):
                summary_state = None
        notes_state, notes = self._resolve_notes_state(cache_data)
        transcript_source, transcript, transcript_structured = (
            self._select_transcript_source(cache_data)
        )
        if transcript is None:
            transcript = "转录文本获取中..."

        llm_config = json.loads(task_info["llm_config"]) if task_info.get("llm_config") else None
        if not llm_config and task_info.get("platform") != "local_upload":
            llm_config = self._get_llm_config_by_view_token(task_info["view_token"])

        # Normalize only the display snapshot; cache validity must still see
        # historical pending drafts as candidates for explicit recalibration.
        snapshot = cache_data
        llm_status = cache_data.get("llm_status") or {}
        if llm_status.get("calibration_status") == CalibrationStatus.PENDING:
            snapshot = {
                **cache_data,
                "llm_status": {**llm_status, "calibration_status": CalibrationStatus.NONE},
            }
        elif "llm_status" not in cache_data:
            processed = cache_data.get("llm_processed")
            cal_stats = (
                processed.get("calibration_stats") if isinstance(processed, dict) else None
            )
            if (
                isinstance(cal_stats, dict)
                and cal_stats.get("calibration_status") == CalibrationStatus.PENDING
            ):
                snapshot = {
                    **cache_data,
                    "llm_processed": {
                        **processed,
                        "calibration_stats": {
                            **cal_stats, "calibration_status": CalibrationStatus.NONE,
                        },
                    },
                }

        payload: Dict[str, Any] = {
            "status": status,
            "title": cache_data.get("title", ""),
            "author": cache_data.get("author", ""),
            "description": cache_data.get("description", ""),
            "url": display_url,
            "summary": summary,
            "summary_state": summary_state,
            "notes": notes,
            "notes_state": notes_state,
            "transcript": transcript,
            "transcript_source": transcript_source,
            "transcript_provenance": resolve_transcript_provenance(
                cache_data,
                cache_data.get("platform") or task_info.get("platform"),
                bool(
                    cache_data.get(
                        "use_speaker_recognition",
                        task_info.get("use_speaker_recognition", False),
                    )
                ),
            ),
            "transcript_structured": transcript_structured,
            "use_speaker_recognition": cache_data.get(
                "use_speaker_recognition", False
            ),
            "created_at": task_info["created_at"],
            "artifact_snapshot": snapshot,
            "cache_dir": cache_data.get("file_path"),
            "llm_config": llm_config,
            "platform": cache_data.get("platform", ""),
        }
        if status == "interrupted":
            payload["interrupted_reason"] = task_info.get("error_message")
            payload["interrupted_at"] = task_info.get("completed_at")
            if transcript_source == "original":
                logger.info(
                    "view-source-fallback-original: "
                    f"task_id={task_info.get('task_id')}"
                )
            logger.info(
                "view token resolved as interrupted: "
                f"task_id={task_info.get('task_id')} "
                f"reason={task_info.get('error_message')}"
            )
        return payload

    def _local_upload_task_info(self, view_token: str) -> Optional[Dict[str, Any]]:
        """Resolve only an independently recorded upload capability, never a legacy blank token."""
        upload = self._cache_manager.get_local_upload_by_view_token(view_token)
        if upload is None:
            return None
        if os.environ.get("VTA_UPLOADS_ENABLED") != "true":
            logger.warning("{}: local upload content read denied while disabled", UPLOAD_DISABLED)
            return None
        if not self._cache_manager.local_upload_share_is_active(upload):
            return None
        return {
            "task_id": upload["root_task_id"],
            "view_token": view_token,
            "url": upload.get("root_url") or "",
            "download_url": upload.get("root_download_url"),
            "platform": upload.get("root_platform"),
            "media_id": upload.get("root_media_id"),
            "use_speaker_recognition": bool(upload.get("root_speaker")),
            "status": upload.get("root_status"),
            "title": upload.get("root_title") or "本地上传",
            "created_at": upload.get("root_created_at"),
            "completed_at": upload.get("root_completed_at"),
            "error_message": upload.get("root_error"),
            "llm_config": upload.get("root_llm_config"),
        }

    def _issued_request_url(self, view_token: str) -> str:
        """Return the request address recorded when this token was issued.

        ``create_task`` writes this row in the same transaction that issues a
        new view_token, and dedup reuse of an existing token never rewrites
        it. Later submissions for the same media only add rows to
        ``task_status``, so the share source is read from the issuance record
        instead of being inferred from whichever task row happens to be the
        oldest survivor. Retention cleanup deletes expired task rows only, so
        losing the issuing row cannot move the source onto a sibling.

        A token without a record yields an empty address; a sibling address
        is not a fallback.
        """
        with self._cache_manager._get_cursor() as cursor:
            cursor.execute(
                "SELECT issued_url, (SELECT platform FROM task_status "
                "WHERE task_status.view_token = view_token_issued_source.view_token LIMIT 1) AS platform "
                "FROM view_token_issued_source WHERE view_token = ?",
                (view_token,),
            )
            row = cursor.fetchone()
        if row is None:
            return ""
        return normalize_share_url(row["issued_url"] or "", row["platform"] or "generic")

    def get_view_data_by_token(self, view_token: str) -> Optional[Dict[str, Any]]:
        """Return the view-page data associated with a view token."""
        if not view_token:
            return None
        try:
            task_info = self._lookup_task_info(view_token)
            if not task_info:
                return None

            # Upload tokens are not stored on task_status.view_token; the
            # root row resolved above is already that upload's own address.
            # Link tokens are shared with later dedup rows, so no task row is
            # authoritative for the source: it comes from the issuance record
            # written when the token was first handed out.
            if view_token.startswith("upload_"):
                display_url = task_info.get("url") or ""
            else:
                display_url = self._issued_request_url(view_token)

            if task_info["status"] in ["queued", "processing", "calibrating"]:
                # 终态任务不展示残留 progress（阶段是从属元数据）；非终态
                # 时把统一阶段入口发布的进度转成展示结构带给 processing.html。
                progress_document = _parse_progress_document(
                    task_info.get("progress")
                )
                return {
                    "status": "processing",
                    "title": task_info.get("title", "转录处理中..."),
                    "url": display_url,
                    "created_at": task_info["created_at"],
                    "stage_progress": build_stage_progress_display(
                        progress_document
                    ),
                }

            read_cache = self._cache_manager.get_cache_strict
            if task_info["status"] == "failed":
                _, _, cache_data = self._resolve_cache_for_task(
                    task_info, exact_only=True, read_cache=read_cache,
                )
                if cache_data:
                    return self._assemble_content_view(
                        task_info, cache_data, display_url, status="interrupted"
                    )
                return {
                    "status": "failed",
                    "title": task_info.get("title", "转录失败"),
                    "url": display_url,
                    "message": task_info.get("error_message") or "转录任务失败，请重新提交",
                }

            platform, media_id, cache_data = self._resolve_cache_for_task(task_info, read_cache=read_cache)
            if platform and media_id:
                if cache_data:
                    return self._assemble_content_view(
                        task_info, cache_data, display_url, status="success"
                    )
                return {
                    "status": "file_cleaned",
                    "title": task_info.get("title", "视频转录"),
                    "url": display_url,
                    "created_at": task_info["created_at"],
                }

            return {
                "status": "incomplete",
                "title": task_info.get("title", "任务信息不完整"),
                "url": display_url,
                "created_at": task_info["created_at"],
            }
        except (OSError, sqlite3.Error, ValueError, RecursionError) as exc:
            logger.error("STORAGE_READ_FAILED view data: {}", exc)
            raise StorageReadError(retryable=isinstance(exc, (OSError, sqlite3.Error))) from exc

    def get_cache_by_view_token_strict(
        self,
        view_token: str,
        *,
        required_optional_fields: Optional[Collection[str]] = None,
        exact_only: Optional[bool] = None,
    ) -> Optional[Dict[str, Any]]:
        """Share-card snapshot. Zero-arg keeps the view/OG contract.

        ``required_optional_fields`` or ``exact_only`` selects the write
        contract: the share card is not read, and the locked snapshot fails
        closed when a declared optional layer is present but omitted or mistyped.
        Storage errors are not swallowed.
        """
        task_info = self._lookup_task_info(view_token)
        if task_info is None:
            return None
        write_contract = required_optional_fields is not None or exact_only is not None
        if (
            not write_contract
            and task_info["status"] in ("queued", "processing", "calibrating")
        ):
            return {"task_info": task_info}
        read_cache = (
            self._write_reader(required_optional_fields)
            if write_contract
            else self._cache_manager.get_cache_strict
        )
        resolved_exact_only = (
            task_info["status"] == "failed" if exact_only is None else exact_only
        )
        _, _, cache_data = self._resolve_cache_for_task(
            task_info,
            exact_only=resolved_exact_only,
            read_cache=read_cache,
            preserve_unusable=write_contract,
        )
        return {**(cache_data or {}), "task_info": task_info}

    def _write_reader(self, required_optional_fields: Optional[Collection[str]]):
        """Write reads skip the share card and validate declared layers in-snapshot."""

        def read_cache(**kwargs):
            cache_data = self._cache_manager.get_cache_strict(
                **kwargs,
                include_optional_card=False,
                required_optional_fields=required_optional_fields or (),
            )
            if required_optional_fields:
                self._require_declared_optional_fields(
                    cache_data, required_optional_fields
                )
            return cache_data

        return read_cache

    def _require_declared_optional_fields(
        self,
        cache_data: Optional[Dict[str, Any]],
        required_optional_fields: Collection[str],
    ) -> None:
        """Reject a returned declared value whose in-memory type is wrong.

        The locked snapshot already rejects a present-but-omitted artifact;
        this guards against a cache return boundary that mistyped or dropped
        the snapshot key. Pure in-memory check, no filesystem access.
        """
        if not required_optional_fields or not cache_data:
            return
        for field in required_optional_fields:
            if field not in _ACTION_OPTIONAL_FILES:
                raise ValueError(f"unknown required optional field: {field}")
            if field not in cache_data:
                continue
            value = cache_data[field]
            filename = _ACTION_OPTIONAL_FILES[field]
            if field in _JSON_OPTIONAL_FIELDS:
                if not isinstance(value, dict):
                    raise CacheGenerationCorruptError(
                        f"required optional artifact is not an object: {filename}"
                    )
            elif not isinstance(value, str):
                raise CacheGenerationCorruptError(
                    f"required optional artifact is not text: {filename}"
                )

    def get_cache_by_view_token(self, view_token: str) -> Optional[Dict[str, Any]]:
        """Return complete cache data plus task information for a view token."""
        if not view_token:
            return None
        try:
            task_info = self._lookup_task_info(view_token)
            if not task_info:
                logger.warning(f"未找到 view_token 对应的任务: {view_token}")
                return None

            platform, media_id, cache_data = self._resolve_cache_for_task(task_info)
            if not platform or not media_id:
                logger.warning(
                    "任务信息不完整，缺少 platform 或 media_id: "
                    f"view_token={view_token}, platform={platform}, media_id={media_id}"
                )
                return None

            if cache_data:
                cache_data["task_info"] = task_info
                logger.info(f"通过 view_token 获取缓存成功: platform={platform}, media_id={media_id}")
            return cache_data
        except Exception as exc:
            logger.error(f"通过 view_token 获取缓存失败: {exc}")
            return None

    def _get_llm_config_by_view_token(
        self, view_token: str
    ) -> Optional[Dict[str, Any]]:
        """Find the newest non-empty LLM config for tasks sharing a token."""
        if not view_token or view_token.startswith("upload_"):
            return None
        with self._cache_manager._get_cursor() as cursor:
            cursor.execute(
                """SELECT llm_config FROM task_status
                   WHERE view_token = ?
                     AND llm_config IS NOT NULL
                     AND llm_config != ''
                   ORDER BY created_at DESC
                   LIMIT 1""",
                (view_token,),
            )
            row = cursor.fetchone()
        return json.loads(row["llm_config"]) if row and row["llm_config"] else None


def load_action_cache(
    cache_manager: "CacheManager",
    view_token: str,
    *,
    required_optional_fields: Collection[str] = (),
    exact_only: bool = False,
) -> Optional[Dict[str, Any]]:
    """Strict write-route read. Empty required_optional_fields means no extra LLM layer."""
    return ViewTokenResolver(cache_manager).get_cache_by_view_token_strict(
        view_token,
        required_optional_fields=required_optional_fields,
        exact_only=exact_only,
    )
