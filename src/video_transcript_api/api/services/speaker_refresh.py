"""说话人姓名刷新与标签替换（从 llm_ops.py 拆分）。

包含：
- `structured_dialogs_consistent_with_mapping` / `structured_artifact_is_refreshable`：
  只读一致性/可刷新性判定（transcription.py 排队侧复用同一份实现）
- `_refresh_speaker_names_in_existing_structured_artifact`：calibrate=False 轮的姓名补层刷新
- `_replace_speaker_labels_in_text`：校对文本行首说话人标签的单趟替换
- `_restore_real_names_after_identity_fallback`：identity_fallback 时按指纹校验恢复真名

被测试 monkeypatch 的门面属性（cache_manager / logger）一律在函数体内经
`_facade.<attr>` 动态读取，不在本模块顶层早绑定。
"""

import re
from typing import Any, Dict, Optional, Tuple


def structured_dialogs_consistent_with_mapping(
    structured: Any, mapping: Optional[dict]
) -> bool:
    """判断一份 llm_processed.json 结构化产物（dialogs）里展示的说话人姓名，
    是否与给定的权威 speaker_mapping 一致。

    与下面 _refresh_speaker_names_in_existing_structured_artifact"第三步：
    分叉判定"同一套逐条 speaker_id 比对 idiom（该函数 docstring 里 K5 修复
    (a) 的论证——mapping 整体相等不能替代逐条比对，因为 dialogs 与
    speaker_mapping 是两份独立持久化的产物——同样适用于这里）。提取为独立
    的只读判断函数，供 transcription.py 的"完整命中"判定复用，避免针对
    同一个问题重新发明第二套一致性判断（本地 codex review 第 16 轮 Q3）。

    Args:
        structured: cache_data.get("llm_processed")，可能为 None/非 dict/
            形状不符（一律视为不一致，调用方据此判定需要重建）。
        mapping: 当前权威映射（例如 cache_manager.get_speaker_mapping(...)
            返回结果的 "mapping" 字段）。None 表示调用方自己都拿不到权威
            映射，无法核验——一律视为不一致，交由调用方决定是否需要重建
            （不強行放行一份无法验证的产物）。

    Returns:
        bool: True 表示可信一致，或因旧格式（dialogs 完全没有 speaker_id）
            无法逐条核验而按既有"旧格式兼容"立场放行；False 表示确认存在
            分叉，或产物形状不符/无权威映射可比对。
    """
    if not isinstance(structured, dict) or not isinstance(mapping, dict):
        return False
    dialogs = structured.get("dialogs")
    if not isinstance(dialogs, list) or not dialogs:
        return False
    relevant_dialogs = [d for d in dialogs if isinstance(d, dict)]
    if not relevant_dialogs:
        return False

    # 旧格式兼容：与 _refresh_speaker_names_in_existing_structured_artifact
    # 同一立场——完全没有 speaker_id 的旧 schema 没有原始标签可以精确核验，
    # 不算"不一致"，按既有产物可信处理（避免旧 schema 数据被无谓地反复
    # 判定为需要重建）。
    has_raw_labels = any(d.get("speaker_id") is not None for d in relevant_dialogs)
    if not has_raw_labels:
        return True

    for dialog in relevant_dialogs:
        speaker_id = dialog.get("speaker_id")
        if speaker_id is None or speaker_id not in mapping:
            return False
        if mapping.get(speaker_id) != dialog.get("speaker"):
            return False
    return True


def structured_artifact_is_refreshable(
    structured: Any, mapping: Optional[dict] = None
) -> bool:
    """判断一份 llm_processed.json 结构化产物是否具备"被说话人姓名补层刷新"
    的资格——J2 修复（本地增量复核第 3 轮）。

    此前 transcription.py 排队侧只用 isinstance(structured, dict) 判断"可
    刷新"，但 _refresh_speaker_names_in_existing_structured_artifact 真正
    尝试写入前还有一整套更严格的前置校验（speaker_mapping/dialogs 字段
    完整、dialogs 非空、每条 dialog 都带非空 speaker_id）——排队侧因此会
    对"存在但不可刷新"的产物（空 dict、缺字段、旧 schema、混合 schema、
    空 dialogs）误判为可刷新，排队后白烧一次 LLM 推断，helper 侧再静默
    跳过，结果永远不可见。这里把两处的判定前置抽成同一份实现，从根上
    堵住口径分裂。

    判定分两层：

    - schema 层（结构形状，与具体映射内容无关）：structured 是 dict，
      speaker_mapping 字段是 dict，dialogs 是非空 list，且每一条 dialog
      都是 dict 且带非空 speaker_id——任意一条 dialog 不是 dict（K3，CI
      review 第 3 轮 minor：此前会先过滤掉这类畸形条目、再只校验剩下的，
      混合 dialogs 因此会被误判为可刷新）都直接判定整体不可刷新，不再
      过滤后各自为政。这一层不依赖"新映射"是否已经推断出来，排队时点
      （当前媒体的映射可能尚未解析，甚至压根不需要真实推断）就能判定，
      因此排队侧只需要调用这一层（不传 mapping）。

    - mapping 层（可选）：在 schema 层通过的前提下，进一步要求每条
      dialog 的 speaker_id 都能在给定的 mapping 里解析出一个展示名。只
      有真正持有本轮权威映射的 helper 侧才具备判定这一层的条件，调用时
      显式传入 mapping；排队侧此时点通常拿不到这份映射（本轮可能就是
      要去推断它），因此不传（mapping=None 时这一层直接跳过，只看
      schema 层）。

    Args:
        structured: 待判定的结构化产物（如 cache_data.get("llm_processed")
            / existing_snapshot.get("llm_processed")）。
        mapping: 可选，权威 speaker_mapping（{speaker_id: 展示名}）。为
            None 时只做 schema 层判定；传入 dict 时叠加 mapping 层判定。

    Returns:
        bool: True 表示（在已提供的判定层级下）具备刷新资格。
    """
    if not isinstance(structured, dict):
        return False
    if not isinstance(structured.get("speaker_mapping"), dict):
        return False
    dialogs = structured.get("dialogs")
    if not isinstance(dialogs, list) or not dialogs:
        return False
    # K3（CI review 第 3 轮 minor）：此前先过滤掉非 dict 的畸形 dialog 条目、
    # 再只对剩下的"看起来正常"的条目做校验——混合 dialogs（部分合法 dict、
    # 部分畸形非 dict 条目）因此会被误判为可刷新，实际却只覆盖了其中一部分
    # 内容，且畸形条目本身的存在恰恰说明这份产物形状不可信。现在任意一条
    # 非 dict 条目直接判定整体不可刷新（不再过滤后各自为政），与"结构形状
    # 完整"这条前提保持一致。
    if any(not isinstance(d, dict) for d in dialogs):
        return False
    if any(d.get("speaker_id") is None for d in dialogs):
        return False
    if mapping is not None:
        if any(d.get("speaker_id") not in mapping for d in dialogs):
            return False
    return True


def _refresh_speaker_names_in_existing_structured_artifact(
    *,
    task_id: str,
    platform: str,
    media_id: str,
    use_speaker_recognition: bool,
    expected_files_loc: str,
    existing_snapshot: Optional[dict],
    new_speaker_mapping: Any,
    speaker_inference_source: Optional[str] = None,
    new_speaker_inference_meta: Any = None,
) -> None:
    """补层刷新：calibrate=False 但 infer_speaker_names=True 时，说话人姓名
    推断这一轮会产出全新的 speaker_mapping（并已经由 SpeakerInferencer.infer()
    在本函数运行之前，就先行落盘到 speaker_mapping.json——见该函数的
    save_speaker_mapping 调用），但 _save_llm_results 的 suppress_calibration
    保护为了不让本轮未经校对的占位文本覆盖已有的、真正校对过的
    llm_processed.json，把整个 structured_data 保存都跳过了——这导致查看页
    实际渲染用的 dialogs[i]["speaker"]（渲染时直接读这个字段，见
    utils/rendering/dialog_renderer.py::_render_from_structured_data，不会
    动态回查 speaker_mapping）永远停留在上一次真实校对时解析出的旧姓名，
    "仅补姓名"这一轮的推断结果对用户来说等于没生效（本地 Codex review
    发现，第 3 轮）。

    本轮（第 4 轮）重做的一处：旧实现按"旧 speaker_mapping 反查显示名"
    （{display_name: raw_label}）为 key 定位每条 dialog 对应的原始标签，
    两个不同原始标签共享同一个旧显示名时（如都无法识别、退化成同一个
    通用占位名，或两位嘉宾恰好同名）会用 dict 覆盖语义丢掉其中一个，导致
    该原始标签名下的全部 dialog 被按另一个原始标签的新姓名错误覆盖——
    真实发生过的"张冠李戴"数据损坏，而不只是理论风险。改为直接读取每条
    dialog 自带的 "speaker_id" 字段（SpeakerAwareProcessor._normalize_dialog
    现在会随 "speaker"（显示名）一起保留这个原始标签，schema 演进见该处
    改动），完全不需要反查，天然不会碰撞。

    旧格式兼容：若既有 dialogs 是本次 schema 演进之前产出的（不带
    speaker_id），没有原始标签可以精确定位，不做有损猜测——跳过刷新，
    仅记录一条 warning 说明限制（展示名会在下次完整处理/重新校对、产出
    新schema 的 structured_data 时自然更新）。这种情况不算"刷新失败"：
    重试也无法让一份已经不带 speaker_id 的旧产物凭空长出这个字段，继续
    保留（已经由 infer() 写盘的）新 mapping 不会有任何害处，回滚只会让
    每次请求都白白重烧一次推断 token。

    本轮（第 6 轮，local codex review G4）新增 speaker_inference_source
    门槛：旧实现只按"新旧 mapping 是否相等"判断是否刷新——LLM 调用的瞬时
    故障（网络抖动/限流/超时）在 SpeakerInferencer.infer() 里会退化为
    identity fallback（{label: label}），这个 identity mapping 几乎总是
    不同于已有的、真正推断过的好 mapping，会被"新旧不等就刷新"误判成
    合法更新，直接把已经展示的真名覆盖成"说话人N"占位符，而任务本身仍以
    success 收尾（调用方 _save_llm_results 不知道这次刷新其实是在拿一份
    没有任何真实推断依据的结果搞破坏）。"identity_fallback"（LLM 异常/无
    有效样本/allow_llm=False/说话人列表为空）在这里直接跳过，不触碰既有
    产物；缺省 None（未显式传入）视为放行——生产环境唯一调用方（下方
    _save_llm_results）现在总会显式传入这个字段，宽松默认只是为了兼容
    手工构造调用参数的既有单测，它们本身模拟的就是"本轮真实推断成功"
    这一场景。

    第 7 轮（H6）修正 "cache_hit" 的处理：此前 "cache_hit"（命中已持久化的
    speaker_mapping.json，本轮未发起新的 LLM 调用）与 identity_fallback
    一样被无条件跳过，理由是"既有产物理论上早已与它一致"——但这个假设
    并不总成立：speaker_mapping.json（映射的权威存储）与
    llm_processed.json 内嵌的 dialogs 展示姓名，是两份独立持久化的产物，
    可能因历史部分写入、推断阈值变化等原因各自独立漂移，一旦分叉，旧的
    "无条件跳过"会让这个分叉永久存在、没有任何自愈机会。现在 cache_hit
    仍然零 LLM 成本（本轮确实没有发起新的推断调用），但会往下走到与
    "llm" 来源完全相同的按 speaker_id 逐条比对逻辑：姓名一致则不产生
    多余写入，一旦发现某条 dialog 的展示姓名与刚读到的权威映射不一致，
    照样执行刷新——这正是 cache_hit 命中的映射本该反映的真实状态。

    第 8 轮（K5，本地 codex review）：把决策逻辑整体重构为单一的"是否可
    刷新 -> 是否已经一致 -> 全量原子写入"三段判定，修正三个同源缺陷（都
    是决策逻辑碎片化的产物，此前分散在函数各处、各自独立判断）：

    (a) 此前 "整份 mapping 相等即跳过" 这条捷径只对非 cache_hit 来源
        （即 "llm"/None）保留，理由是"本轮确实刚推断，mapping 不变蕴含
        逐条比对结果也不会变"——但这个假设同样不成立：dialogs 与
        speaker_mapping 是两份独立持久化的产物，即便本轮 llm 推断出的
        新 mapping 恰好与旧 mapping 相等，也不能反推 dialogs 展示名此刻
        已经与它一致（可能是更早一轮 llm 推断成功但展示刷新失败后，
        mapping 通过其它路径被重新写成同一个值）。现在彻底删除这条捷径，
        所有来源统一走下面的逐条 speaker_id 比对来判定是否需要刷新，不
        再看 mapping 整体相等性。

    (b) 此前"是否刷新"由 any()（任意一条 dialog 的姓名变了就整体判定为
        "changed"）驱动，但换算 refreshed_dialogs 时，缺 speaker_id 或
        speaker_id 不在新映射里的 dialog 会被跳过、保留旧姓名——而顶层
        speaker_mapping 仍会整份替换成新映射。这会造成部分提交：产物里
        一部分 dialog 的展示名对应新映射，另一部分仍对应已被替换掉的旧
        映射，内部自相矛盾。现在改为先做一次前置校验：只有当"所有相关
        dialog 都带有非空 speaker_id，且该 speaker_id 都能在新映射里解析
        出姓名"时才认为整体可刷新（refreshable）；只要有一条不满足，就
        整体跳过、不做任何改动（不是失败，语义等同旧格式兼容分支：新
        speaker_mapping 仍会保留，展示名留到下次完整处理时随新 schema 一
        并更新）。可刷新时才继续判断是否存在展示名分叉（divergent），
        分叉时才发生一次全量原子写入——不会再出现只改一部分 dialog、
        mapping 却整份替换的中间态。

    (c) 此前刷新写入失败时，不分来源一律 cache_manager.invalidate_
        speaker_mapping() 回滚——但 "cache_hit" 来源读到的 mapping 是历史
        上已经真实推断、成功持久化过的有效资产，本轮并未产生新的 LLM
        计算；回滚（删除 speaker_mapping.json）会让下一次相同
        input_fingerprint 的请求被错误地判定为缓存未命中，被迫重新真实
        调用一次 LLM，只为找回一份其实一直有效的旧结果。现在回滚只保留
        给 "llm"（含默认 None，视为本轮新持久化）来源；"cache_hit" 来源
        写入失败时保留原有效 mapping 不动，只如实 raise 上报"这次展示
        刷新失败了"，不静默声称成功，也不牵连本该继续有效的历史资产——
        与上面 (b) 的"跳过不算失败，不回滚"要严格区分：这里是"确实尝试
        写入且真正失败"，仍然要 raise，只是不删 mapping。

    第 9-10 轮（V5/G2，PR3 review hardening 二轮）曾在这里加过"无既有产物
    可刷新时，把本轮 structured_data 当首份产物首次落盘"的分支，并给它配
    过一道"既有校对必须确认 FULL 才允许落盘"的门槛（G2）。本轮（H2，增量
    复核）整段移除，原因：

    (a) G2 的 FULL 门槛判错了对象——它核验的是旧 llm_calibrated 文本是否
        完整，不是本轮 structured_data 的来源是否经过校对；suppress_
        calibration=True 恒等于"本轮走 skip_calibration=True 的未校对
        原文"，即便旧校对确认 FULL，把这份原文当结构化产物落盘仍会被
        DialogRenderer 无条件优先渲染，用生肉覆盖/伪装已经完整的校对
        成果，FULL 门槛没能挡住这个问题。

    (b) V5 引入这个分支要解的"结构化产物永远缺失、每次请求都重新排队
        推断、纯烧 LLM token"死循环，已经由 transcription.py 的 X1 修复
        （PR3 review hardening 三轮）在源头解决：当校对层已经真正满足
        （calibrated_layer_satisfied）时，结构化产物单纯缺失不再触发
        need_speaker_names 重排队（见 transcription.py 对应注释），
        所以这里不需要靠"首次落盘"自愈。

    (c) 结构化产物缺失时，DialogRenderer 本就会回退到 llm_calibrated.txt
        的平文本渲染（见 utils/rendering/dialog_renderer.py 的
        "structured" -> "normal" 策略回退），用户仍能看到已完成的校对
        内容，不是功能缺失，只是这一轮"仅补姓名"的推断结果这次不落盘。

    现在没有旧产物可"刷新"时，统一记一条 info 日志说明跳过，不做任何
    写入——与"structured_data 非 dict"的既有跳过语义完全一致，也不再需要
    额外的 structured_data 参数。真正的"这份媒体的第一份结构化产物"，
    仍然只能通过 `not suppress_calibration`（真实完整校对轮）那条完整
    保存分支产生。

    第 11 轮（J2，本地增量复核第 3 轮）：把"是否可刷新"的前置校验（此前
    分散在这里的 has_raw_labels/unresolvable 两段几乎重复的判定）抽成
    独立的模块级函数 structured_artifact_is_refreshable，与
    transcription.py 排队侧判断"要不要排队 need_speaker_names"时用的
    schema 层判定共用同一份实现——此前排队侧只查
    isinstance(cached_structured_for_names, dict)，比这里真正尝试写入前
    的判定宽松得多，"存在但不可刷新"（空 dict、缺字段、旧 schema、混合
    schema、空 dialogs）的产物会被排队侧误判为可刷新，排队后真烧一次
    LLM 推断，这里再静默跳过、结果永远不可见。这个函数把校验拆成
    schema 层（结构形状，排队侧可判）与 mapping 层（speaker_id 能否在
    权威映射里解析出姓名，只有真正持有映射的这里才判得了）两层，本函数
    调用时传入 new_speaker_mapping，两层都会被校验。

    Args:
        existing_snapshot: cache_manager.get_cache(...) 的既有缓存快照
            （调用方已确认非空，因为 suppress_calibration=True 蕴含
            calibrated_exists_before=True，即 existing_snapshot 曾经非空）。
        new_speaker_mapping: 本轮协调器产出的 structured_data["speaker_mapping"]，
            类型未经调用方校验，可能不是 dict（防御性处理）。
        speaker_inference_source: SpeakerAwareProcessor.process() 透传的
            SpeakerInferencer.infer() 返回值里的 "source" 字段
            （"llm"/"cache_hit"/"identity_fallback"/None），见上方说明。
        new_speaker_inference_meta: 本轮协调器产出的
            structured_data["speaker_inference_meta"]（说话人推断 meta，
            含 confidence_level/guess_name/basis）。非空 dict 时随刷新一并
            写入产物，避免补层刷新后新名配旧 meta（v9）。

    Raises:
        OSError: 展示产物刷新真正尝试写入且失败
            （cache_manager.save_llm_result 返回 False）。调用方
            （_save_llm_results）没有包 try/except，异常会照原样传播到
            _handle_llm_task 的外层异常处理，把本次任务标记为 failed。
    """
    # 被测试 monkeypatch 的门面属性：函数体内动态读取，禁止顶层早绑定。
    from . import llm_ops as _facade

    logger = _facade.logger
    cache_manager = _facade.cache_manager

    if speaker_inference_source == "identity_fallback":
        logger.info(
            f"说话人姓名补层：本轮映射来源为 {speaker_inference_source}"
            f"（非本轮真实 LLM 推断），跳过刷新展示产物，避免用占位映射"
            f"覆盖已有好名字: {platform}/{media_id}"
        )
        return

    def _write_structured_artifact(content: dict, *, log_verb: str) -> None:
        """全量原子写入 + 失败回滚（K5 修复 (c) 的落地位置），供"按新映射
        刷新既有产物"分支调用（H2 移除了曾经共用这份逻辑的"无旧产物、
        首次落盘"分支，见本函数 docstring）。写盘失败时，"llm"（含默认
        None）来源要回滚早于本函数已经落盘的 speaker_mapping.json，让
        下一次请求视为缓存未命中、自然重新触发完整推断；"cache_hit" 来源
        读到的是历史上已经真实有效的旧映射，回滚只会让下次相同指纹被迫
        重新调用一次 LLM，因此只如实上报失败、不动它。"""
        save_ok = cache_manager.save_llm_result(
            platform=platform,
            media_id=media_id,
            use_speaker_recognition=use_speaker_recognition, expected_files_loc=expected_files_loc,
            llm_type="structured",
            content=content,
        )
        if save_ok:
            logger.info(
                f"说话人姓名补层已{log_verb}展示产物: "
                f"{platform}/{media_id}/llm_processed.json"
            )
            return
        if speaker_inference_source == "cache_hit":
            logger.error(
                f"说话人姓名补层{log_verb}展示产物失败（cache_hit 来源，保留"
                f"原有效 mapping 不回滚，避免下次相同指纹被迫重新调用 LLM）: "
                f"{platform}/{media_id}"
            )
        else:
            logger.error(f"SPEAKER-REFRESH-FAILED task_id={task_id} {platform}/{media_id} artifact=llm_processed.json")
            cache_manager.invalidate_speaker_mapping(
                platform, media_id, expected_files_loc=expected_files_loc,
                use_speaker_recognition=use_speaker_recognition,
            )
        raise OSError(f"说话人姓名补层{log_verb}展示产物失败: {task_id}")

    old_structured = (existing_snapshot or {}).get("llm_processed")
    if not isinstance(old_structured, dict):
        # H2（增量复核）：没有旧产物可"刷新"时不再把本轮 skip_calibration=True
        # 产出的未校对原文当首份产物落盘（此前的 V5/G2 分支，已整段移除，
        # 理由详见本函数 docstring）。结构化产物缺失时 DialogRenderer 本就
        # 回退到 llm_calibrated.txt 的平文本渲染，用户不会因此丢失已完成的
        # 校对内容；这份媒体真正的首份结构化产物，只能来自真实完整校对轮
        # （not suppress_calibration）的完整保存分支。
        logger.info(f"说话人姓名补层：无既有结构化产物可刷新，跳过: {platform}/{media_id}")
        return
    if not isinstance(new_speaker_mapping, dict):
        return  # 本轮没有可用的新映射，无需刷新

    # J2 修复（本地增量复核第 3 轮）：可刷新性前置校验统一收口到
    # structured_artifact_is_refreshable——与 transcription.py 排队侧的
    # schema 层判定共用同一份实现（该函数 docstring 有完整分层说明），不
    # 再各自维护一套"存在但不可刷新"的校验逻辑（旧格式缺 speaker_id、
    # 混合 schema、空 dialogs 等，此前分散成 has_raw_labels/unresolvable
    # 两段几乎重复的判定）。这里额外传入 new_speaker_mapping，叠加排队侧
    # 看不到的 mapping 层校验（speaker_id 必须能在本轮新映射里解析出
    # 姓名）。任何一层没通过都整体跳过、不做任何改动——不是失败，不回
    # 滚、不 raise：新 speaker_mapping 仍会保留，展示名留到下次完整处理
    # （重新校对）时随新 schema 一并更新。
    if not structured_artifact_is_refreshable(old_structured, new_speaker_mapping):
        logger.warning(
            f"说话人姓名补层：既有结构化产物不满足刷新前置条件（缺 "
            f"speaker_mapping/dialogs 字段、dialogs 为空、存在缺失或未被"
            f"本轮新映射覆盖的 speaker_id，或是 schema 演进前的旧格式），"
            f"跳过刷新展示产物: {platform}/{media_id}"
        )
        return

    # 只在非 dict 的畸形条目上原样透传（理论防御，正常产物不会出现）；
    # 分叉判定只看这些结构完整的候选。
    old_dialogs = old_structured["dialogs"]
    relevant_dialogs = [d for d in old_dialogs if isinstance(d, dict)]

    # 分叉判定（K5 修复 (a)）——不再看"新旧整份 mapping 是否相等"这个
    # 捷径（所有来源统一走这里，不再区分 llm/cache_hit）：mapping 相等
    # 不能反推 dialogs 展示名已经与它一致，必须逐条按 speaker_id 比对
    # 展示名与新映射，只要有一条不一致就判定为分叉，需要刷新。
    divergent = any(
        new_speaker_mapping.get(d["speaker_id"]) != d.get("speaker")
        for d in relevant_dialogs
    )
    if not divergent:
        logger.info(f"说话人姓名补层：新旧姓名一致，无需刷新展示产物: {platform}/{media_id}")
        return

    # 全量原子写入：既然已确认全部可解析，直接按新映射重写每一条相关
    # dialog 的展示名，不再是"部分改、部分不改"。
    refreshed_dialogs = [
        {**d, "speaker": new_speaker_mapping[d["speaker_id"]]} if isinstance(d, dict) else d
        for d in old_dialogs
    ]
    refreshed_structured = {
        **old_structured,
        "dialogs": refreshed_dialogs,
        "speaker_mapping": new_speaker_mapping,
    }
    if isinstance(new_speaker_inference_meta, dict) and new_speaker_inference_meta:
        refreshed_structured["speaker_inference_meta"] = new_speaker_inference_meta
    # 刷新真正尝试写入且失败时的回滚语义（K5 修复 (c)，按来源区分，与上面
    # 三处"跳过不算失败"的 return 严格区分——这里是真正尝试写入、真正
    # 失败）统一走 _write_structured_artifact。
    _write_structured_artifact(refreshed_structured, log_verb="刷新")


def _replace_speaker_labels_in_text(text: str, name_replacements: Dict[str, str]) -> str:
    """按行首说话人标签替换文本中的占位名（V2 修复，PR3 review hardening）。

    calibrated_text（"校对文本"）由 SpeakerAwareProcessor._build_text_from_dialogs
    按 `f"{speaker}：{text}"`、以 "\n\n" 连接每条对话拼接而成——说话人名
    永远只出现在每条对话文本的行首、紧跟一个全角冒号"："。按"行首 + 冒号"
    这个固定形状做正则替换，不会误伤正文里偶然出现的同名字样（比如某位
    嘉宾在发言内容里恰好提到了另一位说话人的名字）。

    identity_fallback 场景下 speaker_mapping 是恒等映射（{label: label}），
    本轮 calibrated_text 里每行的占位名因此就是原始 speaker_id 本身，与
    _restore_real_names_after_identity_fallback() 按 speaker_id 生成的
    name_replacements 的 key 天然对应，不存在多个 speaker_id 共享同一占位
    文本、替换互相冲突的可能。

    Args:
        text: 待替换的 calibrated_text（或同样按该格式拼接的其它文本，如
            "文本过短"分支用作总结兜底的校对文本副本）。
        name_replacements: {占位标签: 真实姓名}，通常来自
            _restore_real_names_after_identity_fallback() 的返回值。

    Returns:
        str: 替换后的文本；text 或 name_replacements 为空时原样返回。
    """
    if not text or not name_replacements:
        return text
    # 过滤掉空 key、以及新旧同名的无效映射（替换了也没有可观察变化）。
    mapping = {
        old_label: new_name
        for old_label, new_name in name_replacements.items()
        if old_label and old_label != new_name
    }
    if not mapping:
        return text

    # Y2 修复（PR3 review hardening 加固轮）：单趟替换，而不是对每个
    # (old_label, new_name) 逐项迭代替换。
    #
    # 级联问题：旧写法里每一轮 pattern.sub() 都作用在上一轮已经被替换过的
    # `replaced` 字符串上——如果某个 new_name 恰好等于后续某一轮要匹配的
    # old_label（例如映射里同时有 "Speaker2" -> "Alice" 和 "S1" ->
    # "Speaker2"），处理顺序恰好先处理 S1 时，"S1：" 先被换成 "Speaker2："，
    # 紧接着下一轮 "Speaker2" -> "Alice" 又把这行刚生成的 "Speaker2：" 二次
    # 替换成 "Alice："——这一行本该保留的是"Speaker2"这个真实姓名，却被误
    # 伤成了"Alice"。改为把全部旧标签一次性编译进同一个 alternation 正则，
    # 一趟 re.sub() 扫描原始文本、按位置逐个匹配替换，每个匹配位置只被
    # 处理一次，不存在"用上一轮结果喂给下一轮"的机会。
    # alternation 分支按标签长度降序排列：避免短标签恰好是另一个长标签前缀
    # 时，正则引擎优先匹配到较短分支导致边界匹配错误（例如 "S1" 与
    # "S10" 同时存在时，必须优先尝试匹配 "S10"）。
    #
    # 转义问题：re.sub 的 replacement 参数如果是字符串，会解释其中的反
    # 斜杠转义与分组引用（如 "\1"、"\g<name>"）——如果姓名恰好包含这类
    # 字符（LLM 生成的姓名理论上什么字符都可能出现），会导致输出被破坏
    # 甚至直接抛 re.error。用 lambda（可调用对象）作为 replacement 时，
    # re.sub 会把其返回值当纯字面量直接拼接，不做任何转义解释，天然避免
    # 这个问题。
    ordered_labels = sorted(mapping, key=len, reverse=True)
    pattern = re.compile(
        r"^(" + "|".join(re.escape(label) for label in ordered_labels) + r")：",
        re.MULTILINE,
    )
    return pattern.sub(lambda m: mapping[m.group(1)] + "：", text)


def _restore_real_names_after_identity_fallback(
    *,
    platform: str,
    media_id: str,
    existing_snapshot: Optional[dict],
    structured_data: dict,
) -> Tuple[dict, Dict[str, str]]:
    """本轮说话人推断退化为 identity_fallback 时，用既有产物里真实推断过的
    姓名修补本轮刚生成的 dialogs/speaker_mapping（按 speaker_id 精确匹配），
    不触碰本轮新产出的文本/时间戳等其它字段。

    R4 修复（PR3 review hardening）：_save_llm_results 的"完整结构化保存"
    分支（calibrate=True 这一轮，即 not suppress_calibration）此前无条件
    把本轮 structured_data 整体写盘，不检查 speaker_inference_source——
    "fallback 不覆盖既有好姓名"这条保护（G4）只接入了 suppress_calibration
    分支调用的 _refresh_speaker_names_in_existing_structured_artifact。一次
    临时 LLM 故障（网络抖动/限流/超时）就足以让 SpeakerInferencer.infer()
    退化为 identity fallback（{label: label}），而这条完整保存路径会把它
    原样落盘，把历史上已经真实推断出的姓名覆盖成"Speaker1"之类的占位符，
    任务仍以 success 收尾。

    与 _refresh_speaker_names_in_existing_structured_artifact 的"全量原子
    写入"步骤同一思路、应用方向相反：那边是 calibrate=False 这一轮"用新
    mapping 刷新旧 dialogs"（校对文本继续沿用旧的，只补姓名），这里是
    calibrate=True 这一轮"用旧 mapping 修补新 dialogs"——本轮同时做了真实
    校对，校对产出的文本必须落盘，但说话人推断这一步本身失败了，不能让
    占位名盖掉已经验证过的真实姓名。

    找不到可比对的既有产物/旧 mapping 时原样返回 structured_data，不做
    任何改动——identity_fallback 的占位名此时是唯一可用的结果，不算回归。

    V2 修复（PR3 review hardening）：此前只修补了 structured_data，
    calibrated_text（"校对文本"）在调用本函数之前已经从 result_dict 提取
    成局部变量并落盘，完成正文渲染与任务终态快照
    （terminal_snapshot）也都在 _save_llm_results 返回之后直接消费调用方
    那份未经修补的 result_dict——查看页的结构化数据显示的是修补后的真名，
    主文本/通知/快照却仍是 identity_fallback 的占位名，自相矛盾。调用方
    （_save_llm_results）现在把本函数的调用挪到了 calibrated_text 被提取
    为局部变量之前，并消费下面新增的 name_replacements 返回值对
    calibrated_text 做同步的占位名替换（见 _replace_speaker_labels_in_text）；
    本函数自身只负责生成这份"占位标签 -> 真实姓名"映射，不关心它具体被
    用在哪些消费点。

    V3 修复（PR3 review hardening）：此前恢复只按 speaker_id 字符串匹配
    old_mapping，不验证 old_mapping 所在的 llm_processed.json 对应的
    diarization 输入是否与本轮相同——diarization 重跑后，同一个
    speaker_id（如 "SPEAKER_00"）完全可能对应不同的物理说话人，仅按
    字符串相等直接复用旧姓名会把历史身份错配给本轮的陌生人并持久化。
    llm_processed.json（old_structured 的来源）本身不携带
    input_fingerprint；携带它的是独立持久化的 speaker_mapping.json（见
    cache_manager.save_speaker_mapping/get_speaker_mapping）。这里复用
    既有指纹设施：从 existing_snapshot 里与 old_structured 同批落盘、
    LLM 阶段不会重写的原始转录（transcript_data）反推本轮说话人集合与
    SpeakerInferencer.input_fingerprint，再调用
    cache_manager.get_speaker_mapping() 校验它是否与磁盘上的
    speaker_mapping.json 精确匹配（fingerprint + speakers 集合 +
    source="llm" 三者都吻合，这也是该方法自身一贯的既有语义，不是本次
    新增的校验口径）——不匹配（含完全没有可比对的指纹信息，比如旧格式
    历史数据从未写过 speaker_mapping.json）一律跳过恢复，保留本轮的
    raw 标签，如实反映"这一轮没有可信的姓名依据"，不再靠 speaker_id
    字符串巧合去赌是不是同一个人。

    V4 修复（PR3 review hardening 二轮）：V3 引入的指纹校验此前形同虚设——
    verified_mapping 只用来做 None 判断（"要不要恢复"），恢复循环实际取名字
    仍然读未经校验的 old_mapping，二者是两个独立来源，指纹对得上也不代表
    old_mapping 里的具体姓名跟 verified_mapping 一致。现在恢复循环里
    `speaker_id in old_mapping`/`old_mapping[speaker_id]` 统一改成读
    verified_mapping，old_mapping 只保留作为"是否存在任何历史映射值得
    尝试恢复"的前置判断，不再是姓名的实际来源。

    Args:
        existing_snapshot: cache_manager.get_cache(...) 的既有缓存快照，
            可能为 None（全新任务，没有可比对的历史姓名）。同时提供
            V3 指纹校验所需的 transcript_data 字段。
        structured_data: 本轮协调器产出的
            {"dialogs": [...], "speaker_mapping": {...}}。

    Returns:
        Tuple[dict, Dict[str, str]]:
            - structured_data：姓名已按可能情况修补过的结构化数据；未发生
              修补时原样返回传入的对象。
            - name_replacements：{本轮占位标签: 恢复后的真实姓名}，仅包含
              真正发生了替换的条目；调用方用它对 calibrated_text 做同步的
              行首说话人标签替换。未发生修补（含指纹校验未通过被跳过）时
              为空 dict。
    """
    # 被测试 monkeypatch 的门面属性：函数体内动态读取，禁止顶层早绑定。
    from . import llm_ops as _facade

    logger = _facade.logger
    cache_manager = _facade.cache_manager

    old_structured = (existing_snapshot or {}).get("llm_processed")
    if not isinstance(old_structured, dict):
        return structured_data, {}
    old_mapping = old_structured.get("speaker_mapping")
    if not isinstance(old_mapping, dict) or not old_mapping:
        return structured_data, {}

    dialogs = structured_data.get("dialogs")
    if not isinstance(dialogs, list):
        return structured_data, {}

    # ---- V3：指纹边界校验，理清两个文件谁携带指纹 ----
    # llm_processed.json（old_structured）不携带 input_fingerprint；
    # speaker_mapping.json（cache_manager.get_speaker_mapping 的读侧）才
    # 携带。本轮"真实"指纹从当前 transcript_data 现算，与
    # transcription.py 分层缓存预检、SpeakerInferencer.infer() 内部缓存
    # 命中判断用的是同一份既有指纹设施（SpeakerInferencer.
    # extract_speaker_labels/input_fingerprint），不新建第二套算法。
    from ...llm.core.speaker_inferencer import SpeakerInferencer

    current_transcript_data = (existing_snapshot or {}).get("transcript_data")
    current_dialogs = (
        current_transcript_data.get("segments", [])
        if isinstance(current_transcript_data, dict)
        else (current_transcript_data or [])
    )
    current_speakers = SpeakerInferencer.extract_speaker_labels(current_dialogs)
    # 指纹纳入元数据与裁决规则版本（card-vta-261015-speaker-evidence）：与
    # transcription.py 分层缓存预检同源——existing_snapshot 就是
    # cache_manager.get_cache() 的返回，title/author/description 取自同一份
    # 缓存快照，与写侧 SpeakerInferencer.infer() 用的元数据一致。
    verified_mapping = (
        cache_manager.get_speaker_mapping(
            platform,
            media_id,
            expected_files_loc=existing_snapshot.get("files_loc"),
            use_speaker_recognition=bool(existing_snapshot.get("use_speaker_recognition")),
            input_fingerprint=SpeakerInferencer.input_fingerprint(
                current_speakers,
                current_dialogs,
                title=(existing_snapshot or {}).get("title") or "",
                author=(existing_snapshot or {}).get("author") or "",
                description=(existing_snapshot or {}).get("description") or "",
            ),
            speakers=current_speakers,
        )
        if current_speakers
        else None
    )
    if verified_mapping is None:
        logger.info(
            f"identity_fallback 姓名恢复：本轮输入指纹与既有 "
            f"speaker_mapping.json 不一致（或无法确定指纹），跳过恢复、"
            f"保留本轮 raw 标签，避免跨 diarization 错配真实身份: "
            f"{platform}/{media_id}"
        )
        return structured_data, {}

    # V4 修复（PR3 review hardening 二轮）：恢复的姓名来源必须是上面刚做过
    # 指纹校验的 verified_mapping，不能是未经校验的 old_mapping——此前这里
    # 仍从 old_mapping（llm_processed.json 内嵌、不携带 input_fingerprint
    # 的旧映射）取名字，verified_mapping 只被用来决定"要不要恢复"（None
    # 检查），却从未被用作恢复内容的实际来源，V3 的指纹校验因此形同虚设：
    # 只要 old_mapping 存在且指纹恰好也验证通过，取到的名字仍然可能是
    # old_mapping 里过期/不一致的值。old_mapping 在这里只保留作为"是否
    # 值得尝试恢复"的前置存在性判断（避免没有任何历史映射时白算一次指纹），
    # 具体姓名一律读 verified_mapping。
    #
    # verified_mapping 是 cache_manager.get_speaker_mapping() 的返回值，
    # 形状是 {"mapping": {speaker_id: 展示名}, "meta": {...},
    # "low_confidence": [...]}（get_speaker_mapping 内部经
    # _speaker_mapping_result_is_valid 校验过，非 None 时 "mapping" 一定是
    # dict 且覆盖 current_speakers 全集），真正的姓名表在它的 "mapping" 键
    # 下，不是 verified_mapping 本身。
    verified_names_by_speaker = verified_mapping.get("mapping") or {}

    restored_mapping = dict(structured_data.get("speaker_mapping") or {})
    restored_dialogs = []
    changed = False
    name_replacements: Dict[str, str] = {}
    for dialog in dialogs:
        if isinstance(dialog, dict):
            speaker_id = dialog.get("speaker_id")
            if speaker_id in verified_names_by_speaker:
                old_name = verified_names_by_speaker[speaker_id]
                current_label = dialog.get("speaker")
                if current_label != old_name:
                    dialog = {**dialog, "speaker": old_name}
                    changed = True
                    if isinstance(current_label, str) and current_label:
                        name_replacements[current_label] = old_name
                restored_mapping[speaker_id] = old_name
        restored_dialogs.append(dialog)

    if not changed:
        return structured_data, {}

    logger.info(
        f"说话人推断本轮退化为 identity_fallback，已用既有真实姓名修补本轮"
        f"新产物的说话人标签（校对文本等其它字段不受影响）: {platform}/{media_id}"
    )
    return (
        {**structured_data, "dialogs": restored_dialogs, "speaker_mapping": restored_mapping},
        name_replacements,
    )
