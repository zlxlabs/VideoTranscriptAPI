"""LLM 结果持久化（从 llm_ops.py 拆分）。

包含：
- `_atomic_write_json`：tmp + os.replace 的原子 JSON 写
- `_save_llm_results`：分层缓存保护下的产物落盘与诚实状态合并

被测试 monkeypatch 的门面属性（cache_manager / logger /
normalize_processing_options / _atomic_write_json 以及两个说话人 helper）一律
在函数体内经 `_facade.<attr>` 动态读取，不在本模块顶层早绑定。
"""

import hashlib
import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from ...i18n import get_language
from ...utils.llm_status import (
    CALIBRATION_GENERATION_KEY,
    CALIBRATION_PENDING_TASK_ID_KEY,
    CALIBRATION_TRANSCRIPT_FINGERPRINT_KEY,
    SUMMARY_TRANSCRIPT_FINGERPRINT_KEY,
    TRANSCRIPT_SOURCE_FINGERPRINT_KEY,
    CalibrationStatus,
    ChaptersStatus,
    SummaryStatus,
    calibration_content_matches_published,
    mint_calibration_generation,
)


class CalibrationPublishDowngrade(RuntimeError):
    """A worse calibration round was not published."""


def _atomic_write_json(path: Path, data: dict) -> None:
    """tmp + os.replace 原子写 JSON，避免消费方（og 卡 B 的出图接口）读到
    写了一半的文件（og 卡 A 卡面约束；与 cache_manager._atomic_write 同一
    模式，不在其上加间接层只因 cache_manager.py 不在本卡修改范围内）。

    Raises:
        Exception: 序列化或替换失败时原样向上抛。
    """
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
    """保存 LLM 处理结果到缓存

    Args:
        task_id: 任务 ID
        platform: 平台标识
        media_id: 媒体 ID
        use_speaker_recognition: 是否使用说话人识别
        result_dict: LLM 处理结果字典
        calibrate_only: 是否仅校对模式
        summary_backfill: 仅校对模式下是否需要补写 summary 文件
            （原任务缺失 llm_summary.txt 时由 _handle_llm_task 置为 True）
        processing_options: 本轮处理深度开关 {"calibrate": bool, "summarize": bool}，
            None 时按全流程兜底（向后兼容旧调用方，包括本模块所有既有单测）。
            用于分层缓存场景下的"已存在层不覆盖"保护：仅当某一层在本轮开始前
            已经存在、且本轮 processing_options 未请求该层时才会抑制写入。
        plain_structured_active: 本轮是否命中 plain 源结构化校对路由（T8 S4，
            由 _handle_llm_task 按 _prepare_llm_content 的 list 路由结果计算）。
            为 True 时结构化产物落盘 gate 与 use_speaker_recognition 等价放宽，
            并在写入内容顶层打 provenance "mode": "plain_structured"。

    Returns:
        Optional[dict]: 本次实际落盘的"有效"状态
            {"calibration_status": ..., "summary_status": ...,
             "chapters_status": ...}（值可能为 None，表示该层本轮未触碰、
            旧值原样保留）。platform/media_id 缺失时返回 None（沿用早退语义，
            调用方应据此跳过覆盖 result_dict）。
    """
    # 被测试 monkeypatch 的门面属性与兄弟 helper：函数体内动态读取，禁止顶层早绑定。
    from . import llm_ops as _facade

    logger = _facade.logger
    cache_manager = _facade.cache_manager
    normalize_processing_options = _facade.normalize_processing_options
    _atomic_write_json = _facade._atomic_write_json
    _replace_speaker_labels_in_text = _facade._replace_speaker_labels_in_text
    _refresh_speaker_names_in_existing_structured_artifact = (
        _facade._refresh_speaker_names_in_existing_structured_artifact
    )
    _restore_real_names_after_identity_fallback = (
        _facade._restore_real_names_after_identity_fallback
    )

    # 注意：这里不提前把"校对文本"取成局部变量——calibrated_text 的赋值
    # 挪到了下面 media_lock 内、identity_fallback 姓名恢复完成之后（V2
    # 修复，PR3 review hardening）。提前在这里 result_dict.get() 出来的
    # 局部变量是不可变字符串的一份快照，不会随后续对 result_dict 的原地
    # 修改而更新，会绕开姓名恢复直接引用修补前的旧文本。
    summary_text, expected_files_loc = result_dict.get("内容总结"), result_dict.get("expected_files_loc")
    skip_summary = result_dict.get("skip_summary", False)
    stats = result_dict.get("stats", {})
    models_used = result_dict.get("models_used", {})
    artifact_sources = result_dict.get("artifact_sources", {})
    if not isinstance(artifact_sources, dict):
        artifact_sources = {}
    round_content_fingerprint = result_dict.get("calibration_content_fingerprint")
    raw_transcript_fp = result_dict.get(TRANSCRIPT_SOURCE_FINGERPRINT_KEY)
    transcript_source_fp = (
        raw_transcript_fp.strip()
        if isinstance(raw_transcript_fp, str) and raw_transcript_fp.strip()
        else None
    )
    calibrate_success = result_dict.get("calibrate_success", True)
    summary_success = result_dict.get("summary_success", True)

    # summary_status："诚实状态模型"三态 + None（"本轮未尝试"）。
    # 用 sentinel 区分"调用方没传这个键"（旧/手工构造的 result_dict，例如
    # test_recalibrate.py 里手工拼的 dict）和"调用方传了 None"（协调器在
    # calibrate_only 且未 backfill 时显式给出的"本轮未尝试生成总结"信号）——
    # 二者语义完全不同，前者要从旧的 skip_summary/summary_success 派生等价状态
    # 以保持向后兼容；后者必须原样保留 None，交给下面的 save_llm_status 走
    # "不覆盖旧值"的合并语义，否则会把已有的 GENERATED 状态误伪装成新状态。
    _MISSING = object()
    summary_status = result_dict.get("summary_status", _MISSING)
    if summary_status is _MISSING:
        if skip_summary:
            summary_status = SummaryStatus.SKIPPED_SHORT
        elif summary_success:
            summary_status = SummaryStatus.GENERATED
        else:
            summary_status = SummaryStatus.FAILED

    # chapters_status：协调器显式 None = 本轮未尝试；缺键时视为未尝试（兼容
    # 旧测试/调用方），不伪造状态。
    chapters_status = result_dict.get("chapters_status", _MISSING)
    if chapters_status is _MISSING:
        chapters_status = stats.get("chapters_status")
    chapters_payload_list = result_dict.get("chapters") or stats.get("chapters") or []
    chapters_fingerprint = (
        result_dict.get("chapters_fingerprint")
        or stats.get("chapters_fingerprint")
    )
    chapters_segment_count = (
        result_dict.get("chapters_segment_count")
        if result_dict.get("chapters_segment_count") is not None
        else stats.get("chapters_segment_count")
    )
    chapters_source_kind = (
        result_dict.get("chapters_source_kind")
        or stats.get("chapters_source_kind")
        or "none"
    )
    # chapters_error：章节层失败原因原文（协调器把它写进 stats["chapters_error"]，
    # GENERATED 时为 None、FAILED 时为 ChaptersResult.error）。顶层优先、stats 兼底，
    # 两者都没有则视为本轮无失败信息（None → save_llm_status 合并语义不更新；
    # generated 状态下的旧错误清除由 save_llm_status 内部强制完成）。
    chapters_error = result_dict.get("chapters_error")
    if chapters_error is None:
        chapters_error = stats.get("chapters_error")

    # 保存 LLM 模型配置到数据库
    if models_used:
        cache_manager.update_task_llm_config(task_id, models_used)
        logger.info(
            f"LLM模型配置已保存: {task_id}"
        )

    if not (platform and media_id):
        return None

    # ---- 分层缓存保护：判断本轮是否需要"已存在层不覆盖"，整段持媒体锁 ----
    # processing_options 缺省按全流程兜底，此时 calibrate_requested/summarize_requested
    # 均为 True，need_snapshot 恒为 False，不会发起额外的 get_cache 查询——保证本函数
    # 现有全部调用方（包括不传 processing_options 的旧测试）行为完全不变。
    #
    # 加锁范围覆盖"判断层是否已存在 -> 写入产物 -> 合并落盘状态"整段
    # （codex-review R3 #1）：同一媒体的两个并发任务（例如任务 A 只要
    # summarize、任务 B 只要 calibrate）如果不共享这把锁，A 在判断阶段拍下
    # 的"校对层不存在"快照会在 B 写入真实校对产物之后过期——A 恢复执行后
    # 仍会用这份过期快照，把自己的格式化原文/占位内容当作"层不存在时的
    # 兜底"覆盖到 B 刚写好的真实产物之上，破坏"缓存产物只增不减"的分层
    # 缓存不变式。cache_manager.media_lock 是 RLock，本函数末尾调用的
    # save_llm_status 内部也会请求同一把锁，同线程可重入，不会死锁。
    with cache_manager.media_lock(platform, media_id):
        processing_options = normalize_processing_options(processing_options)
        calibrate_requested = processing_options.get("calibrate", True)
        summarize_requested = processing_options.get("summarize", True)
        chapters_requested = processing_options.get("chapters", True)

        calibrated_exists_before = False
        summary_exists_before = False
        chapters_generated_before = False
        existing_snapshot = None
        publication_snapshot = None
        snapshot_loaded = False
        need_snapshot = (
            (not calibrate_requested)
            or (not summarize_requested)
            or (not chapters_requested)
        )
        if need_snapshot:
            existing_snapshot = cache_manager.get_cache_strict(
                platform,
                media_id,
                use_speaker_recognition=use_speaker_recognition,
                exact_variant=True,
                include_optional_card=False,
            )
            publication_snapshot = existing_snapshot
            snapshot_loaded = True
            if existing_snapshot:
                calibrated_exists_before = "llm_calibrated" in existing_snapshot
                summary_exists_before = "llm_summary" in existing_snapshot
                prior_chapters_status = (
                    (existing_snapshot.get("llm_status") or {}).get("chapters_status")
                )
                chapters_generated_before = (
                    prior_chapters_status == ChaptersStatus.GENERATED
                    and "llm_chapters" in existing_snapshot
                )

        # 校对层已存在、且本轮未请求（重新）校对 -> 抑制写入，保护已有的真实产物
        # 不被本轮 skip_calibration=True 产出的占位内容覆盖。
        suppress_calibration = calibrated_exists_before and not calibrate_requested

        # ---- V2 修复（PR3 review hardening）：identity_fallback 姓名恢复
        # 提前到所有消费点之前 ----
        # 背景：R4 修复（_restore_real_names_after_identity_fallback）此前
        # 只修补了下面"完整结构化保存"分支里的 structured_data，但
        # calibrated_text（"校对文本"）在函数最顶部就已经从 result_dict
        # 提取成局部变量、完成正文渲染与任务终态快照
        # （terminal_snapshot）也都在本函数返回之后直接消费调用方那份
        # 未经修补的 result_dict——查看页的结构化数据显示的是修补后的
        # 真名，主文本/通知/快照却仍是 identity_fallback 的占位名，自相
        # 矛盾。
        #
        # 修法：把恢复动作挪到本函数最早可行的位置（suppress_calibration
        # 刚算出来、calibrated_text 尚未被提取为局部变量之前），原地修改
        # result_dict 这个"单一权威副本"——_handle_llm_task 里
        # terminal_snapshot/完成正文渲染消费的正是同一个 dict
        # 对象，原地修改自动对它们可见，沿用
        # _restore_cached_summary_for_notification 已经在用的同一种
        # "调用方传入的 dict 原地修改"写法。下面 calibrated_text 的提取
        # 相应挪到这里之后，读到的就是修补后的值。
        #
        # 仅在 not suppress_calibration 时才尝试（与 R4 原有的生效范围
        # 保持一致）：suppress_calibration 分支走的是另一套 G4 保护机制
        # _refresh_speaker_names_in_existing_structured_artifact，那里
        # 自己会按 speaker_inference_source 跳过 identity_fallback，不需要
        # 也不应该被这里重复处理。
        if (
            use_speaker_recognition
            and not suppress_calibration
            and isinstance(result_dict.get("structured_data"), dict)
            and stats.get("speaker_inference_source") == "identity_fallback"
        ):
            if not snapshot_loaded:
                publication_snapshot = cache_manager.get_cache_strict(
                    platform,
                    media_id,
                    use_speaker_recognition=use_speaker_recognition,
                    exact_variant=True,
                    include_optional_card=False,
                )
                snapshot_loaded = True
            snapshot_for_names = publication_snapshot
            restored_structured, name_replacements = _restore_real_names_after_identity_fallback(
                platform=platform,
                media_id=media_id,
                existing_snapshot=snapshot_for_names,
                structured_data=result_dict["structured_data"],
            )
            if name_replacements:
                result_dict["structured_data"] = restored_structured
                raw_calibrated_text = result_dict.get("校对文本")
                if isinstance(raw_calibrated_text, str):
                    result_dict["校对文本"] = _replace_speaker_labels_in_text(
                        raw_calibrated_text, name_replacements,
                    )

        calibrated_text = result_dict.get("校对文本", "")

        # 总结层的"关闭"语义二次判定：
        # - 已有真实产物（GENERATED/SKIPPED_SHORT 都会落盘文件）-> 本轮未触碰，
        #   保留旧值（None，走 save_llm_status 的合并语义）。
        # - 尚无产物 -> 用户首次显式关闭总结，记为 DISABLED（区别于"文本过短跳过"）。
        # calibrate_only 且未 backfill 的 recalibrate 分支维持原样：summary_status
        # 此时已是协调器给出的 None（"本轮未尝试"），不需要在这里重新判定。
        if not (calibrate_only and not summary_backfill) and not summarize_requested:
            summary_status = None if summary_exists_before else SummaryStatus.DISABLED

        # chapters 层 suppress / DISABLED（R5）：
        # - 本轮未请求 chapters 且协调器给出 None（未尝试）：若已有任意真实状态
        #   （含 GENERATED / SKIPPED_* / FAILED）则保留；尚无状态则记 DISABLED。
        # - 本轮请求了 chapters 时用协调器输出原样（含 force recompute）。
        # - 已有 GENERATED 且本轮未请求 -> 绝不覆盖章节文件（只增不减）。
        suppress_chapters_artifact = (
            not chapters_requested and chapters_generated_before
        )

        # 保存校对文本：即便校对全降级为 NONE（诚实状态模型里"尝试但完全失败"），
        # 处理器返回的 calibrated_text 仍是一份可用的兜底产物（分段/分块降级后的
        # 格式化原文，见 plain_text_processor/speaker_aware_processor 的 fallback
        # 分支），必须落盘——此前 calibrate_success=False 时整段跳过保存，导致
        # 查看页只能 str() 原始 dict 展示，且相同请求会因为"缓存里没有
        # llm_calibrated.txt"反复重跑 LLM（codex-review R4 #2）。calibration_status
        # 仍如实记为 NONE（下面 save_llm_status 那行不变）——"产物已落盘"和
        # "校对未成功"是两件事，不再互相矛盾。

        # 发布单调：本轮校对结果劣于已发布结果时不覆盖（issues #417 / #418）。
        # 触发条件是「本轮这层没真正拿到完整校对」，含 PENDING（快轨占位——它不是
        # 比 NONE 更好的结果，而是根本没校对，同样不得覆盖已发布的真校对稿）。
        if calibrate_requested and stats.get("calibration_status") in (
            None,
            CalibrationStatus.NONE,
            CalibrationStatus.PARTIAL,
            CalibrationStatus.PENDING,
        ):
            if not snapshot_loaded:
                publication_snapshot = cache_manager.get_cache_strict(
                    platform,
                    media_id,
                    use_speaker_recognition=use_speaker_recognition,
                    exact_variant=True,
                    include_optional_card=False,
                )
                snapshot_loaded = True
            snapshot = publication_snapshot
            if isinstance(snapshot, dict) and snapshot.get("files_loc") == expected_files_loc:
                previous = (snapshot.get("llm_status") or {}).get("calibration_status")
                incoming = stats.get("calibration_status")
                worse = previous == CalibrationStatus.FULL or (
                    previous == CalibrationStatus.PARTIAL
                    and incoming in (
                        None, CalibrationStatus.NONE, CalibrationStatus.PENDING,
                    )
                )
                # 只按原始转录内容指纹判断同一输入（不看模型、提示词等处理配置）；
                # 已发布稿或本轮缺该指纹时按同一输入保守保护，不覆盖更好结果。
                if worse and calibration_content_matches_published(
                    snapshot, round_content_fingerprint=round_content_fingerprint,
                ):
                    message = (
                        f"calibration-publish-downgrade-skipped task_id={task_id} "
                        f"published_status={previous} incoming_status={incoming}"
                    )
                    logger.warning(message)
                    raise CalibrationPublishDowngrade(message)

        # ---- write-ahead 撤销 llm_status.json（S1，PR3 review hardening）----
        # 必须在下面任何一次产物文件重写之前完成：本函数只有在"全部产物写入
        # 都成功"时才会执行到末尾的 save_llm_status 调用（下面任意一次
        # save_llm_result 失败都会直接 raise，跳过末尾那次调用）。修复前的
        # bug 正是：中途失败后，旧的 llm_status.json 原样留在磁盘，继续为
        # "新校对文本 + 旧总结/旧结构化"这份此刻并不存在过的混合产物背书；
        # 下一次请求把它当完整缓存直接返回，静默不一致且跳过重试。
        #
        # 撤销后返回的旧内容（old_llm_status）供下面"层未触碰、按合并语义
        # 保留旧值"的位置显式回填——不能继续依赖 save_llm_status 自己读磁盘
        # 做 merge：那次读取此刻只会读到刚被撤销的空文件（见
        # cache_manager.invalidate_llm_status 文档）。
        #
        # 并发读取窗口：撤销 -> 重写 -> 写新状态整段仍在本函数顶部
        # `with cache_manager.media_lock(...)` 持锁范围内；另一个请求的并发
        # 读取（如 transcription.py 的分层缓存命中判定）不经过这把锁，如果
        # 恰好落在撤销之后、新状态写完之前，会读到"状态缺失"，按既有判定
        # 逻辑视为未确认完成、触发一次真实重算——是可接受的保守行为（多算
        # 一次，不会返回错误产物）。并发写入则被这把 media lock 完全阻塞，
        # 不会有两个写者同时撤销/重写同一份状态文件。
        def _validated_artifact_source(layer: str) -> Optional[dict]:
            source = artifact_sources.get(layer)
            if not isinstance(source, dict):
                return None
            fingerprint = source.get("source_fingerprint")
            recipe_version = source.get("recipe_version")
            if (
                not isinstance(fingerprint, str)
                or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None
                or not isinstance(recipe_version, str)
                or not recipe_version
            ):
                return None
            return source

        calibrated_saved = not suppress_calibration
        summary_will_save = (
            not (calibrate_only and not summary_backfill)
            and (
                (summary_status == SummaryStatus.GENERATED and summary_text is not None)
                or summary_status == SummaryStatus.SKIPPED_SHORT
            )
        )
        chapters_will_save = (
            not (
                suppress_chapters_artifact
                or (chapters_status is None and not chapters_requested)
            )
            and chapters_status == ChaptersStatus.GENERATED
        )
        # Every publication validates status fail-closed during invalidation below.
        # A full strict snapshot is needed only for provenance/layer preservation,
        # keeping the default write path free of cache probes.
        need_prewrite_snapshot = (
            (calibrated_saved and _validated_artifact_source("calibration") is not None)
            or (summary_will_save and _validated_artifact_source("summary") is not None)
            or chapters_will_save
        )
        if need_prewrite_snapshot and not snapshot_loaded:
            publication_snapshot = cache_manager.get_cache_strict(
                platform,
                media_id,
                use_speaker_recognition=use_speaker_recognition,
                exact_variant=True,
                include_optional_card=False,
            )
            snapshot_loaded = True

        old_llm_status = cache_manager.invalidate_llm_status(
            platform, media_id, use_speaker_recognition=use_speaker_recognition, expected_files_loc=expected_files_loc,
        )
        if not isinstance(old_llm_status, dict):
            old_llm_status = {}

        old_artifact_provenance = old_llm_status.get("artifact_provenance")
        old_artifact_layers = (
            old_artifact_provenance.get("layers", {})
            if isinstance(old_artifact_provenance, dict)
            and old_artifact_provenance.get("schema_version") == "artifact-provenance-v1"
            and isinstance(old_artifact_provenance.get("layers"), dict)
            else {}
        )
        final_artifact_layers = dict(old_artifact_layers)

        calibration_generation = (
            mint_calibration_generation(task_id) if calibrated_saved else None
        )
        if calibrated_saved:
            if not cache_manager.save_llm_result(
                platform=platform,
                media_id=media_id,
                use_speaker_recognition=use_speaker_recognition, expected_files_loc=expected_files_loc,
                llm_type="calibrated",
                content=calibrated_text,
            ):
                raise OSError("failed to persist calibrated artifact")
            if calibrate_success:
                logger.info(f"校对文本已保存到缓存: {task_id}")
            else:
                logger.warning(f"校对全部降级为原文，仍落盘兜底格式化文本: {task_id}")
        else:
            logger.info(f"校对层已存在且本轮未请求重新校对，跳过覆盖: {task_id}")

        # 保存总结文本：按 summary_status 三态（+DISABLED/保留）分支（不再用
        # skip_summary/summary_success 二元判定——旧逻辑里 skip_summary 与
        # summary_success 永远互补，导致"文本过短"分支实际不可达，"生成失败"
        # 被悄悄吞掉，既不落盘校对文本兜底也不报错）
        summary_saved = False
        chapters_saved = False
        effective_chapters_status = chapters_status
        if calibrate_only and not summary_backfill:
            logger.info(f"仅校对模式，保留原有总结文件: {task_id}")
        elif summary_status == SummaryStatus.GENERATED:
            if summary_text is not None:
                logger.info(f"保存LLM总结到缓存: {task_id}")
                if not cache_manager.save_llm_result(
                    platform=platform,
                    media_id=media_id,
                    use_speaker_recognition=use_speaker_recognition, expected_files_loc=expected_files_loc,
                    llm_type="summary",
                    content=summary_text,
                ):
                    raise OSError("failed to persist summary artifact")
                summary_saved = True
            else:
                logger.warning(f"总结状态为 generated 但文本为空，跳过保存: {task_id}")
        elif summary_status == SummaryStatus.SKIPPED_SHORT:
            # 文本过短、用校对文本作为总结的兜底展示：与上面 calibrated_saved 同理，
            # 即便校对全降级为 NONE，calibrated_text 也是可用的兜底格式化文本，
            # 不再要求 calibrate_success——否则该组合下 llm_summary.txt 永久缺失，
            # 复现同一类"产物缺失导致反复重跑"的问题（codex-review R4 #2 的自洽延伸）。
            logger.info(f"文本过短，保存校对文本作为总结: {task_id}")
            if not cache_manager.save_llm_result(
                platform=platform,
                media_id=media_id,
                use_speaker_recognition=use_speaker_recognition, expected_files_loc=expected_files_loc,
                llm_type="summary",
                content=calibrated_text,
            ):
                raise OSError("failed to persist short-summary artifact")
            summary_saved = True
        elif summary_status == SummaryStatus.FAILED:
            # 关键修复：总结失败不再把校对文本复制成总结文件，避免"生成失败"被
            # 伪装成"文本过短"的正常路径（诚实状态模型的核心诉求）
            logger.warning(f"总结生成失败，不落盘复制校对文本: {task_id}")
        elif summary_status == SummaryStatus.DISABLED:
            logger.info(f"总结已禁用（本任务未启用内容总结），不生成总结文件: {task_id}")
        elif summary_status is None and not summarize_requested:
            logger.info(f"总结层已存在且本轮未请求生成总结，保留原有总结文件: {task_id}")
        else:
            logger.warning(f"总结状态未知或仍在处理中({summary_status})，跳过保存总结文件: {task_id}")

        # ---- share card 文案落盘（og 大图卡片，卡 A；与 llm_summary.txt 始终对应）----
        # 保留路径（不动文件）：仅校对模式（calibrate_only 且未 backfill）、
        # 本轮未请求总结且协调器未尝试（summary_status None）——两种情况下磁盘总结
        # 未被触碰，旧卡仍对应当前总结。
        # 其余（本轮真实尝试总结）先删旧卡：无论本轮总结成败，旧卡都不再保证对应
        # 新总结（SKIPPED_SHORT 会覆盖写校对文本；FAILED 时按锁定决策
        # 「重新总结时先删旧卡」，不留过期卡片）。
        # 本轮 GENERATED 且协调器产出新卡时再原子写入新文件；卡片生成失败只记
        # error 日志（带 task_id 与原因），不写文件、不改终态、不重试。
        # 磁盘触碰前提：result_dict 带 "share_card" 键（即本轮经过 coordinator 的
        # 生产路径）——手工构造的旧式 result_dict（无此键）不动卡片，也不为此
        # 多探一次缓存（保持「全流程默认不探缓存」的分层缓存性能约定）。
        share_card_data = result_dict.get("share_card")
        share_card_error = result_dict.get("share_card_error")
        share_card_touched = not (calibrate_only and not summary_backfill) and (
            summarize_requested or summary_status is not None
        )
        if share_card_touched and "share_card" in result_dict:
            # 设计不变式 2：卡片落盘段（探缓存、删旧卡、原子写）的任何异常都
            # 不得冒泡——任务终态与总结落盘与卡片无关（门禁主审 F1）。隔离
            # 范围只包本段，后面的结构化/chapters 落盘不受影响；异常必须留
            # error 痕迹（task_id + 异常类型 + 信息 + traceback，loguru 的
            # exc_info 等价写法是 opt(exception=True)）。
            try:
                # 卡片是可选旁路产物，按设计不变式 2（F1）若此前未加载快照，
                # 目录查询仍须隔离在 try/except 内，避免旁路读失败打断主产物落盘。
                artifact_cache_for_card = (
                    publication_snapshot
                    if snapshot_loaded
                    else cache_manager.get_cache_strict(
                        platform,
                        media_id,
                        use_speaker_recognition=use_speaker_recognition,
                        exact_variant=True,
                        include_optional_card=False,
                    )
                )
                if artifact_cache_for_card and artifact_cache_for_card.get("file_path"):
                    share_card_path = (
                        Path(artifact_cache_for_card["file_path"]) / "llm_share_card.json"
                    )
                    if share_card_path.exists():
                        share_card_path.unlink()
                        logger.info(
                            f"removed stale share card (summary regenerated): {task_id}"
                        )
                    if summary_status == SummaryStatus.GENERATED and isinstance(
                        share_card_data, dict
                    ):
                        _atomic_write_json(share_card_path, share_card_data)
                        logger.info(f"share card saved: {task_id}")
                    elif share_card_data is None and share_card_error:
                        logger.error(
                            f"share card generation failed, task continues without card: "
                            f"task_id={task_id} reason={share_card_error}"
                        )
                else:
                    # 缓存定位失败（get_cache 空或缺 file_path）：静默跳过会让
                    # 已生成的卡片文案无声丢失（门禁主审 F2），必须留 error；
                    # card_generated 区分「新卡丢失」与「无新卡只是定位不到」。
                    logger.error(
                        f"share card cache path unavailable, card not persisted: "
                        f"task_id={task_id} "
                        f"card_generated={isinstance(share_card_data, dict)}"
                    )
            except Exception as exc:
                logger.opt(exception=True).error(
                    f"share card persistence failed, task continues without card: "
                    f"task_id={task_id} {type(exc).__name__}: {exc}"
                )

        # 保存结构化数据（同样受校对层抑制保护，避免覆盖已有的真实说话人校对结果）。
        # T8 S4：落盘 gate 由仅 use_speaker_recognition 放宽为「或本轮命中 plain
        # 结构化路由」（plain_structured_active，由 _handle_llm_task 透传）。
        # 不再要求 calibrate_success：校对全降级为 NONE 时，speaker_aware_processor
        # 依然会返回一份 dict（chunk 级 fallback 把原文合并回 dialogs，见该处理器的
        # _apply_structured_fallback），是与 calibrated_text 同等地位的兜底产物，
        # 理应一并落盘（codex-review R4 #2），而不是随 calibrate_success=False 被
        # 整体跳过。
        # structured_data 只有内容按"对话列表"路径（speaker_aware_processor）真实处理
        # 时才是 dict——一旦本轮走了纯文本路由（_prepare_llm_content 在
        # transcription_data 缺失/类型异常时会回退纯文本，例如 calibrate_only=True
        # 的 recalibrate 从不设置 processing_options、天然绕过上面的
        # suppress_calibration 保护），协调器返回的 structured_data 就是 None。
        # 不能无条件下标赋值，否则 TypeError 会让本应成功落盘的总结也被判定为
        # 任务失败（codex-review R4 #1）。isinstance 校验兜底：非 dict 时跳过保存，
        # 缓存里已有的结构化产物原样保留（诚实状态模型下"本轮没有新产物"不等于
        # "清空旧产物"）。
        if (
            (use_speaker_recognition or plain_structured_active)
            and not suppress_calibration
            and "structured_data" in result_dict
        ):
            structured_data = result_dict["structured_data"]
            if isinstance(structured_data, dict):
                # 说话人推断退化为 identity_fallback 时的姓名恢复（R4/V2
                # 修复，PR3 review hardening）已经在上面 suppress_calibration
                # 刚算出来时统一处理过，并原地写回了
                # result_dict["structured_data"]——这里读到的 structured_data
                # 已经是恢复后的版本，不需要也不应该再调用一次
                # _restore_real_names_after_identity_fallback（重复调用只会
                # 用同一份 existing_snapshot 再比对一遍，此时 dialog.get
                # ("speaker") 已经等于恢复后的真名，不会再触发任何变化，
                # 纯粹浪费一次判断，还容易让人误以为这里还有独立的保护
                # 逻辑）。
                structured_to_save = dict(structured_data)
                cal_stats_for_save = stats.get("calibration_stats")
                if cal_stats_for_save:
                    structured_to_save["calibration_stats"] = cal_stats_for_save
                if plain_structured_active and not use_speaker_recognition:
                    # T8 S4 provenance：plain 源结构化产物在落盘内容顶层打标，
                    # 供开关回退时渲染策略识别（dialog_renderer
                    # ._is_plain_structured_artifact 认 data["mode"]）。
                    # FunASR/说话人识别产物绝不携带此键。
                    structured_to_save["mode"] = "plain_structured"
                if calibration_generation:
                    structured_to_save[CALIBRATION_GENERATION_KEY] = calibration_generation
                if transcript_source_fp:
                    structured_to_save[TRANSCRIPT_SOURCE_FINGERPRINT_KEY] = transcript_source_fp
                save_ok = cache_manager.save_llm_result(
                    platform=platform,
                    media_id=media_id,
                    use_speaker_recognition=use_speaker_recognition, expected_files_loc=expected_files_loc,
                    llm_type="structured",
                    content=structured_to_save,
                )
                if save_ok:
                    logger.info(f"结构化数据已保存到缓存: {platform}/{media_id}/llm_processed.json")
                else:
                    raise OSError("failed to persist structured artifact")
            else:
                logger.info(
                    f"本轮结构化数据非 dict（{type(structured_data).__name__}，"
                    f"通常因走了纯文本路由），跳过保存，保留缓存中已有的结构化产物: {task_id}"
                )
        elif (
            use_speaker_recognition
            and suppress_calibration
            and isinstance(result_dict.get("structured_data"), dict)
        ):
            # calibrate=False 但 infer_speaker_names=True：上面的分支为了保护
            # 已校对文本跳过了整段 structured_data 保存，这里单独把姓名标签
            # 的更新补回已有产物（见 _refresh_speaker_names_in_existing_
            # structured_artifact 的说明），不然本轮姓名推断结果永远不会
            # 反映到查看页。speaker_inference_source 透传本轮映射的真实来源
            # （SpeakerAwareProcessor.process() 写进 stats，见该函数），由
            # 被调用方决定是否允许刷新——非真实 LLM 推断（identity_fallback/
            # cache_hit）时必须跳过，避免瞬时故障覆盖已有好名字（本地 codex
            # review 第 6 轮 G4）。
            _refresh_speaker_names_in_existing_structured_artifact(
                task_id=task_id,
                platform=platform,
                media_id=media_id,
                use_speaker_recognition=use_speaker_recognition,
                expected_files_loc=expected_files_loc,
                existing_snapshot=existing_snapshot,
                new_speaker_mapping=result_dict["structured_data"].get("speaker_mapping"),
                speaker_inference_source=stats.get("speaker_inference_source"),
                new_speaker_inference_meta=result_dict["structured_data"].get("speaker_inference_meta"),
            )

        # ---- chapters 落盘（仅 GENERATED 写 llm_chapters.json；R4/R5）----
        # 契约见 cache_manager.save_llm_result(llm_type="chapters") 文档注释：
        # start_seg/end_seg = 原始输入列表下标；fingerprint 来自 ChaptersResult。
        if suppress_chapters_artifact or (
            chapters_status is None and not chapters_requested
        ):
            # 本轮未请求：若旧状态存在则保留（effective=None）；否则 DISABLED。
            old_ch = old_llm_status.get("chapters_status")
            if old_ch is not None:
                effective_chapters_status = None
                logger.info(
                    f"chapters layer exists (status={old_ch}) and not requested; "
                    f"preserve: {task_id}"
                )
            else:
                effective_chapters_status = ChaptersStatus.DISABLED
                logger.info(
                    f"chapters disabled for first time (no prior status): {task_id}"
                )
        elif chapters_status == ChaptersStatus.GENERATED:
            chapters_file_payload = {
                "format_version": "v1",
                "source": {
                    "kind": chapters_source_kind,
                    "segment_count": chapters_segment_count or len(chapters_payload_list),
                    "fingerprint": chapters_fingerprint,
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                },
                "chapters": chapters_payload_list,
            }
            if not cache_manager.save_llm_result(
                platform=platform,
                media_id=media_id,
                use_speaker_recognition=use_speaker_recognition, expected_files_loc=expected_files_loc,
                llm_type="chapters",
                content=chapters_file_payload,
            ):
                raise OSError("failed to persist chapters artifact")
            chapters_saved = True
            logger.info(f"chapters artifact saved: {task_id}")
        elif chapters_status in (
            ChaptersStatus.SKIPPED_SHORT,
            ChaptersStatus.SKIPPED_NO_TIMELINE,
            ChaptersStatus.FAILED,
            ChaptersStatus.DISABLED,
        ):
            logger.info(
                f"chapters status={chapters_status}, skip file write: {task_id}"
            )
        elif chapters_status is None:
            logger.info(f"chapters not attempted this round, preserve status: {task_id}")
        else:
            logger.warning(
                f"unknown chapters_status={chapters_status}, skip file write: {task_id}"
            )

        # 写入统一的诚实状态落盘文件 llm_status.json（两条路径都写）。
        # calibration_status/summary_status 为 None 时（本轮未触碰该层）传 None 给
        # save_llm_status，其合并语义会保留旧值，不会把已有的真实状态误覆盖。
        effective_calibration_status = None if suppress_calibration else stats.get("calibration_status")
        effective_calibration_stats = None if suppress_calibration else stats.get("calibration_stats")
        # save_llm_status 用撤销前的完整快照作为基底，未触碰层与未知顶层键
        # 由统一合并逻辑保留，不再在这里逐字段枚举回填。

        if calibrated_saved or summary_saved:
            def record_saved_artifact(layer: str, filename: str) -> Optional[dict]:
                source = _validated_artifact_source(layer)
                if source is None:
                    return None
                fingerprint = source["source_fingerprint"]
                recipe_version = source["recipe_version"]

                artifact_cache = publication_snapshot
                if not artifact_cache:
                    raise FileNotFoundError(
                        f"cache record not found while hashing artifacts for {platform}/{media_id}"
                    )
                artifact_dir = Path(artifact_cache["file_path"])
                output_path = artifact_dir / filename
                output_sha256 = hashlib.sha256(output_path.read_bytes()).hexdigest()
                record = {
                    "schema_version": "artifact-record-v1",
                    "recipe_version": recipe_version,
                    "source_fingerprint": fingerprint,
                    "output_sha256": output_sha256,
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
                if (
                    layer == "calibration"
                    and isinstance(round_content_fingerprint, str)
                    and re.fullmatch(r"[0-9a-f]{64}", round_content_fingerprint) is not None
                ):
                    record["content_fingerprint"] = round_content_fingerprint
                return record

            if calibrated_saved:
                calibration_record = record_saved_artifact(
                    "calibration", "llm_calibrated.txt"
                )
                if calibration_record is None:
                    final_artifact_layers.pop("calibration", None)
                else:
                    final_artifact_layers["calibration"] = calibration_record
            if summary_saved:
                summary_record = record_saved_artifact("summary", "llm_summary.txt")
                if summary_record is None:
                    final_artifact_layers.pop("summary", None)
                else:
                    final_artifact_layers["summary"] = summary_record

        if chapters_saved:
            final_artifact_layers.pop("notes", None)
            chapters_record = final_artifact_layers.get("chapters")
            if not isinstance(chapters_record, dict):
                chapters_record = {}
            else:
                chapters_record = dict(chapters_record)
            chapters_record["language"] = get_language()
            final_artifact_layers["chapters"] = chapters_record

        final_artifact_provenance = (
            {
                "schema_version": "artifact-provenance-v1",
                "layers": final_artifact_layers,
            }
            if final_artifact_layers
            else {}
        )
        status_base = dict(old_llm_status)
        clear_fields = ["notes_status"] if chapters_saved else []
        if chapters_saved:
            notes_removed = False
            prev_notes_status = old_llm_status.get("notes_status")
            artifact_cache_for_notes = publication_snapshot
            if artifact_cache_for_notes and artifact_cache_for_notes.get("file_path"):
                resolved_files_loc = artifact_cache_for_notes.get("files_loc")
                if expected_files_loc and resolved_files_loc != expected_files_loc:
                    logger.warning(
                        f"notes-invalidation-generation-mismatch task_id={task_id} "
                        f"expected_files_loc={expected_files_loc} "
                        f"resolved_files_loc={resolved_files_loc}"
                    )
                else:
                    notes_path = (
                        Path(artifact_cache_for_notes["file_path"]) / "llm_notes.txt"
                    )
                    if notes_path.exists():
                        notes_path.unlink(missing_ok=True)
                        notes_removed = True
            if notes_removed or prev_notes_status is not None:
                logger.warning(
                    f"notes-invalidated-by-chapters-recompute task_id={task_id} "
                    f"prev_notes_status={prev_notes_status} file_removed={notes_removed}"
                )
        if calibrated_saved:
            status_base[CALIBRATION_GENERATION_KEY] = calibration_generation
        for layer_saved, layer_fp_key in (
            (calibrated_saved, CALIBRATION_TRANSCRIPT_FINGERPRINT_KEY),
            (summary_saved, SUMMARY_TRANSCRIPT_FINGERPRINT_KEY),
        ):
            if not layer_saved:
                continue
            if transcript_source_fp is not None:
                status_base[layer_fp_key] = transcript_source_fp
            elif layer_fp_key in status_base:
                status_base.pop(layer_fp_key, None)
                clear_fields.append(layer_fp_key)
        if calibrated_saved:
            if effective_calibration_status == CalibrationStatus.PENDING:
                pending_task_id = (
                    result_dict.get(CALIBRATION_PENDING_TASK_ID_KEY) or task_id
                )
                if isinstance(pending_task_id, str) and pending_task_id.strip():
                    status_base[CALIBRATION_PENDING_TASK_ID_KEY] = (
                        pending_task_id.strip()
                    )
            elif CALIBRATION_PENDING_TASK_ID_KEY in status_base:
                status_base.pop(CALIBRATION_PENDING_TASK_ID_KEY, None)
                clear_fields.append(CALIBRATION_PENDING_TASK_ID_KEY)
        status_updates = {
            "platform": platform,
            "media_id": media_id,
            "use_speaker_recognition": use_speaker_recognition, "expected_files_loc": expected_files_loc,
            "calibration_status": effective_calibration_status,
            "calibration_stats": effective_calibration_stats,
            "summary_status": summary_status,
            "chapters_status": effective_chapters_status,
            "chapters_error": chapters_error,
            "base_status": status_base,
            "clear_fields": tuple(clear_fields) if clear_fields else None,
        }
        if final_artifact_provenance or old_artifact_provenance is not None:
            status_updates["artifact_provenance"] = final_artifact_provenance
        cache_manager.save_llm_status(**status_updates)

    # calibrated_saved 覆盖了"即便 calibrate_success=False（NONE 全降级）仍落盘
    # 兜底文本"的新语义（codex-review R4 #2）——不能再单纯用 calibrate_success
    # 判断"是否保存了任何文件"，否则 NONE 场景会被误报为"未保存任何结果文件"。
    if calibrated_saved or summary_saved or chapters_saved:
        logger.info(f"LLM结果已保存到缓存: {platform}/{media_id}")
    else:
        logger.warning(f"LLM处理全部失败，未保存任何结果文件: {task_id}")

    return {
        "calibration_status": effective_calibration_status,
        "summary_status": summary_status,
        "chapters_status": effective_chapters_status,
    }
