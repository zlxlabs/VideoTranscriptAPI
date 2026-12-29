"""Stage a complete LLM publication before advancing the cache pointer."""

import hashlib
import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from ...cache.variant_isolation import resolve_variant_artifact_dir
from ...i18n import get_language
from ...utils.llm_status import (
    CALIBRATION_GENERATION_KEY,
    CALIBRATION_TRANSCRIPT_FINGERPRINT_KEY,
    CHAPTERS_SKIP_STATUSES,
    CHAPTERS_TIMELINE_FINGERPRINT_KEY,
    CHAPTERS_TRANSCRIPT_FINGERPRINT_KEY,
    SUMMARY_TRANSCRIPT_FINGERPRINT_KEY,
    TRANSCRIPT_SOURCE_FINGERPRINT_KEY,
    CalibrationStatus,
    ChaptersStatus,
    SummaryStatus,
    calibration_content_matches_published,
    chapter_timeline_fingerprint,
    mint_calibration_generation,
    snapshot_chapter_timeline,
    snapshot_transcript_fingerprint,
)


class CalibrationPublishDowngrade(RuntimeError):
    """A worse calibration round was not published."""


def _atomic_write_json(path: Path, data: dict) -> None:
    """Write JSON without exposing a partial file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def _save_llm_results(
    task_id: str,
    platform: str,
    media_id: str,
    use_speaker_recognition: bool,
    result_dict: dict,
    calibrate_only: bool,
    summary_backfill: bool = False,
    processing_options: Optional[dict] = None,
    plain_structured_active: bool = False,
):
    """Publish one round, preserving layers this round did not request."""
    from . import llm_ops as _facade

    logger = _facade.logger
    cache_manager = _facade.cache_manager
    stats = result_dict.get("stats", {})
    models_used = result_dict.get("models_used", {})
    if models_used:
        cache_manager.update_task_llm_config(task_id, models_used)
    if not (platform and media_id):
        return None

    expected_files_loc = result_dict.get("expected_files_loc")
    variant = dict(use_speaker_recognition=use_speaker_recognition)
    options = _facade.normalize_processing_options(processing_options)
    calibrate_requested = options.get("calibrate", True)
    summarize_requested = options.get("summarize", True)
    chapters_requested = options.get("chapters", True)
    round_content_fingerprint = result_dict.get("calibration_content_fingerprint")
    raw_transcript_fp = result_dict.get(TRANSCRIPT_SOURCE_FINGERPRINT_KEY)
    transcript_source_fp = raw_transcript_fp.strip() or None if isinstance(raw_transcript_fp, str) else None
    if "summary_status" in result_dict:
        summary_status = result_dict["summary_status"]
    elif result_dict.get("skip_summary", False):
        summary_status = SummaryStatus.SKIPPED_SHORT
    else:
        summary_status = SummaryStatus.GENERATED if result_dict.get("summary_success", True) else SummaryStatus.FAILED
    chapters_status = result_dict.get("chapters_status", stats.get("chapters_status"))
    chapters_error = result_dict.get("chapters_error")
    if chapters_error is None:
        chapters_error = stats.get("chapters_error")
    touch_summary = not calibrate_only or summary_backfill

    with cache_manager.media_lock(platform, media_id):
        # Validate the handoff before making decisions based on the current snapshot.
        published = resolve_variant_artifact_dir(
            cache_manager, platform, media_id, **variant,
            expected_files_loc=expected_files_loc, caller="_save_llm_results",
        )
        if published is None:
            raise FileNotFoundError(f"exact cache variant not found for {platform}/{media_id}")
        snapshot = cache_manager.get_cache_strict(
            platform, media_id, **variant, exact_variant=True, include_optional_card=False,
        )
        old_status = snapshot.get("llm_status") or {}
        calibrated_saved = calibrate_requested or "llm_calibrated" not in snapshot
        if not touch_summary:
            summary_status = None
        elif not summarize_requested:
            summary_status = None if "llm_summary" in snapshot else SummaryStatus.DISABLED
        if not chapters_requested and (
            chapters_status is None
            or (old_status.get("chapters_status") == ChaptersStatus.GENERATED and "llm_chapters" in snapshot)
        ):
            chapters_status = None if old_status.get("chapters_status") is not None else ChaptersStatus.DISABLED

        incoming = stats.get("calibration_status")
        previous = old_status.get("calibration_status")
        worse = incoming in (None, CalibrationStatus.NONE, CalibrationStatus.PARTIAL) and (
            previous == CalibrationStatus.FULL or (
                previous == CalibrationStatus.PARTIAL and incoming in (None, CalibrationStatus.NONE)
            )
        )
        if calibrate_requested and worse and calibration_content_matches_published(
            snapshot, round_content_fingerprint=round_content_fingerprint,
        ):
            message = (
                f"calibration-publish-downgrade-skipped task_id={task_id} "
                f"published_status={previous} incoming_status={incoming}"
            )
            logger.warning(message)
            raise CalibrationPublishDowngrade(message)

        structured_data = result_dict.get("structured_data")
        if (use_speaker_recognition and calibrated_saved and isinstance(structured_data, dict)
                and stats.get("speaker_inference_source") == "identity_fallback"):
            restored, replacements = _facade._restore_real_names_after_identity_fallback(
                platform=platform, media_id=media_id, existing_snapshot=snapshot,
                structured_data=structured_data,
            )
            if replacements:
                result_dict["structured_data"] = structured_data = restored
                if isinstance(result_dict.get("校对文本"), str):
                    result_dict["校对文本"] = _facade._replace_speaker_labels_in_text(
                        result_dict["校对文本"], replacements,
                    )
        calibrated_text = result_dict.get("校对文本", "")

        with cache_manager.stage_llm_publication(
            platform, media_id, **variant, expected_files_loc=expected_files_loc,
        ) as staged:
            mapping_write = result_dict.pop("speaker_mapping_write", None)
            if mapping_write is not None:
                cache_manager.write_speaker_mapping(staged, **mapping_write)

            calibration_generation = mint_calibration_generation(task_id) if calibrated_saved else None
            if calibrated_saved:
                cache_manager.write_llm_artifact(staged, "calibrated", calibrated_text)

            summary = None
            if touch_summary:
                if summary_status == SummaryStatus.GENERATED:
                    summary = result_dict.get("内容总结")
                elif summary_status == SummaryStatus.SKIPPED_SHORT:
                    summary = calibrated_text
            summary_saved = summary is not None
            if summary_saved:
                cache_manager.write_llm_artifact(staged, "summary", summary)

            if touch_summary and "share_card" in result_dict and (summarize_requested or summary_status is not None):
                card_path = staged / "llm_share_card.json"
                card = result_dict["share_card"]
                if summary_status == SummaryStatus.GENERATED and isinstance(card, dict):
                    _facade._atomic_write_json(card_path, card)
                else:
                    card_path.unlink(missing_ok=True)
                    if card is None and result_dict.get("share_card_error"):
                        logger.error(
                            "share card generation failed, task continues without card: task_id={} reason={}",
                            task_id, result_dict["share_card_error"],
                        )

            structured_to_save = None
            if calibrated_saved and (use_speaker_recognition or plain_structured_active) and isinstance(structured_data, dict):
                structured_to_save = dict(structured_data)
                if stats.get("calibration_stats"):
                    structured_to_save["calibration_stats"] = stats["calibration_stats"]
                if plain_structured_active and not use_speaker_recognition:
                    structured_to_save["mode"] = "plain_structured"
                structured_to_save[CALIBRATION_GENERATION_KEY] = calibration_generation
                if transcript_source_fp:
                    structured_to_save[TRANSCRIPT_SOURCE_FINGERPRINT_KEY] = transcript_source_fp
            elif use_speaker_recognition and not calibrated_saved and isinstance(structured_data, dict):
                structured_to_save = _facade._refresh_speaker_names_in_existing_structured_artifact(
                    existing_snapshot=snapshot,
                    new_speaker_mapping=structured_data.get("speaker_mapping"),
                    speaker_inference_source=stats.get("speaker_inference_source"),
                    new_speaker_inference_meta=structured_data.get("speaker_inference_meta"),
                )
            if structured_to_save is not None:
                cache_manager.write_llm_artifact(staged, "structured", structured_to_save)

            chapters_saved = chapters_status == ChaptersStatus.GENERATED
            if chapters_saved:
                chapters = result_dict.get("chapters") or stats.get("chapters") or []
                segment_count = result_dict.get("chapters_segment_count")
                if segment_count is None:
                    segment_count = stats.get("chapters_segment_count")
                cache_manager.write_llm_artifact(staged, "chapters", {
                    "format_version": "v1",
                    "source": {
                        "kind": result_dict.get("chapters_source_kind") or stats.get("chapters_source_kind") or "none",
                        "segment_count": segment_count or len(chapters),
                        "fingerprint": result_dict.get("chapters_fingerprint") or stats.get("chapters_fingerprint"),
                        "generated_at": datetime.now(timezone.utc).isoformat(),
                    },
                    "chapters": chapters,
                })
                notes_path = staged / "llm_notes.txt"
                notes_removed = notes_path.is_file()
                notes_path.unlink(missing_ok=True)
                if notes_removed or old_status.get("notes_status") is not None:
                    logger.warning(
                        f"notes-invalidated-by-chapters-recompute task_id={task_id} "
                        f"prev_notes_status={old_status.get('notes_status')} file_removed={notes_removed}"
                    )

            updates = {
                "calibration_status": incoming if calibrated_saved else None,
                "calibration_stats": stats.get("calibration_stats") if calibrated_saved else None,
                "summary_status": summary_status,
                "chapters_status": chapters_status,
                "chapters_error": chapters_error,
                CALIBRATION_GENERATION_KEY: calibration_generation,
            }
            clear_fields = ["notes_status"] if chapters_saved else []
            chapter_skipped = chapters_status in CHAPTERS_SKIP_STATUSES
            if not chapter_skipped and chapters_status is not None:
                clear_fields.append(CHAPTERS_TIMELINE_FINGERPRINT_KEY)
            for updated, key, fingerprint in (
                (calibrated_saved, CALIBRATION_TRANSCRIPT_FINGERPRINT_KEY, transcript_source_fp),
                (summary_saved, SUMMARY_TRANSCRIPT_FINGERPRINT_KEY, transcript_source_fp),
                (chapters_saved or chapter_skipped, CHAPTERS_TRANSCRIPT_FINGERPRINT_KEY,
                 transcript_source_fp or (snapshot_transcript_fingerprint(snapshot) if chapter_skipped else None)),
            ):
                if updated:
                    if fingerprint is None:
                        clear_fields.append(key)
                    else:
                        updates[key] = fingerprint
            if chapters_status == ChaptersStatus.SKIPPED_NO_TIMELINE:
                updates[CHAPTERS_TIMELINE_FINGERPRINT_KEY] = "none"
            elif chapter_skipped:
                pending = dict(snapshot)
                if structured_to_save is not None:
                    pending["llm_processed"] = json.loads((staged / "llm_processed.json").read_bytes())
                pending["llm_status"] = {**old_status, **{k: v for k, v in updates.items() if v is not None}}
                for field in clear_fields:
                    pending["llm_status"].pop(field, None)
                segments, _ = snapshot_chapter_timeline(pending)
                updates[CHAPTERS_TIMELINE_FINGERPRINT_KEY] = chapter_timeline_fingerprint(segments)

            old_provenance = old_status.get("artifact_provenance")
            layers = {}
            if (isinstance(old_provenance, dict)
                    and old_provenance.get("schema_version") == "artifact-provenance-v1"
                    and isinstance(old_provenance.get("layers"), dict)):
                layers.update(old_provenance["layers"])
            artifact_sources = result_dict.get("artifact_sources", {})
            for saved, layer, filename in (
                (calibrated_saved, "calibration", "llm_calibrated.txt"),
                (summary_saved, "summary", "llm_summary.txt"),
            ):
                if not saved:
                    continue
                source = artifact_sources.get(layer) if isinstance(artifact_sources, dict) else None
                if not isinstance(source, dict):
                    layers.pop(layer, None)
                    continue
                fingerprint, recipe_version = source.get("source_fingerprint"), source.get("recipe_version")
                if (not isinstance(fingerprint, str) or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None
                        or not isinstance(recipe_version, str) or not recipe_version):
                    layers.pop(layer, None)
                    continue
                record = {
                    "schema_version": "artifact-record-v1",
                    "recipe_version": recipe_version,
                    "source_fingerprint": fingerprint,
                    "output_sha256": hashlib.sha256((staged / filename).read_bytes()).hexdigest(),
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "producer_version": os.environ.get("GIT_SHA", "").strip() or "unknown",
                    "generation_kind": source.get("generation_kind", "unknown"),
                    "actual_model": "unknown",
                    "prompt_version": "unknown",
                    "language": get_language(),
                }
                requested_model = source.get("requested_model")
                if isinstance(requested_model, str) and requested_model:
                    record["requested_model"] = requested_model
                if (layer == "calibration" and isinstance(round_content_fingerprint, str)
                        and re.fullmatch(r"[0-9a-f]{64}", round_content_fingerprint) is not None):
                    record["content_fingerprint"] = round_content_fingerprint
                layers[layer] = record
            if chapters_saved:
                layers.pop("notes", None)
                chapters_record = layers.get("chapters")
                layers["chapters"] = {
                    **(chapters_record if isinstance(chapters_record, dict) else {}),
                    "language": get_language(),
                }
            if layers or old_provenance is not None:
                updates["artifact_provenance"] = (
                    {"schema_version": "artifact-provenance-v1", "layers": layers} if layers else {}
                )
            cache_manager.write_llm_status(staged, updates, clear_fields=clear_fields)

    logger.info("Published LLM artifacts: {}/{} task_id={}", platform, media_id, task_id)
    return {
        "calibration_status": updates["calibration_status"],
        "summary_status": summary_status,
        "chapters_status": chapters_status,
    }
