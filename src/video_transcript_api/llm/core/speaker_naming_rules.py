"""说话人命名规则 v9 的新增通路与防误标收口。

card-vta-261207-speaker-algo（SPEAKER_EVIDENCE_RULES_VERSION=9）把四块新逻辑
集中到本模块，speaker_inferencer.py 已达行数上限零余量，只做精简接线：

- **泛称黑名单**：完整候选名为通用泛称（老板/老师/主持/主播/host 等）时，
  证据核对侧拒绝、档位侧落 none，泛称不得冒充人名；带姓氏的称呼
  （王老师/郭律师）不受影响。
- **全量严格呼叫-回应回查**：dialog_address 的 quote 未进采样区/旁证缓存
  （如旁证预算裁剪的合格呼叫句）时，基于完整 dialogs 复核呼叫-回应结构：
  quote 单段逐字命中他人发言段 P（非目标本人），且 P 之后窗口内首个非空
  发言段的说话人恰为目标说话人（非自答、无插话）。任何一环不成立即
  fail-closed 拒绝。
- **solo_host_metadata / duo_roster_exclusion 两条 medium 推测通路**：
  结构前提全部由程序核对（唯一主导说话人、双人名单排除锚定等），LLM 只
  提供角色与核对通过的候选名；任何一条前提不成立整条通路关闭。
- **同视频撞名保护统一收口**：所有命名通路结束后，不同说话人解析出相同
  名字（casefold）时高档保留、低档回退占位符，同级双方回退，结果与遍历
  顺序无关。
"""

import re
from typing import Any, Dict, List, Optional, Tuple

# 泛称黑名单：完整候选名（strip().casefold()）精确命中即拦截。带姓氏的
# 称呼（王老师/郭律师/冯律）不是完整命中，正常通过。
GENERIC_HONORIFIC_NAMES = frozenset({
    "老板", "老师", "同学", "朋友", "主持", "主持人", "嘉宾",
    "主播", "大家", "观众", "host", "guest", "speaker",
})

# solo_host_metadata：单主播主导 + 多连麦者的元数据推测通路 tier 值。
SOLO_HOST_EVIDENCE_TIER = "solo_host_metadata"

# duo_roster_exclusion：双人简介名单排除法通路 tier 值。
DUO_ROSTER_EVIDENCE_TIER = "duo_roster_exclusion"

# 主导说话人的发言条数占比下限（base dialogs 口径，与 duo 通路同源）。
SOLO_HOST_MIN_SHARE = 0.45

# 中英文显示名标注（与现行复合名同一套措辞）。
_TIER_MARKERS = {
    "title_credit": "标题关联推测",
    "author_host": "作者关联推测",
    "description_roster": "简介关联推测",
}


def is_generic_honorific_name(name: Any) -> bool:
    """候选名是否为无姓氏的通用泛称；非字符串一律不算。"""
    if not isinstance(name, str):
        return False
    return name.strip().casefold() in GENERIC_HONORIFIC_NAMES


def verify_call_response_full_scan(
    quote: str,
    dialogs: Optional[List[Dict]],
    target_speaker: str,
) -> Optional[Dict]:
    """在完整对话时间轴上做严格呼叫-回应回查。

    判据（全部满足才算命中，否则返回 None）：
    - quote 单段逐字命中某他人发言段 P（P 的说话人不是目标说话人本人；
      quote 出现在目标本人段落不构成他人呼叫，跳过继续找其他段）；
    - P 之后 ``SpeakerInferencer._CALL_RESPONSE_WINDOW`` 段窗口内的**首个
      非空发言段**的说话人恰为目标说话人——首个应答者是别人（转述/插话）
      或 P 的说话人自答都不成立。

    命中时返回 corroboration 元数据（与旁证缓存条目同形状，另带
    ``full_scan: True`` 标注来源），供 meta 审计。
    """
    from .speaker_inferencer import SpeakerInferencer

    if not isinstance(quote, str) or not quote:
        return None
    target = str(target_speaker)
    for idx, dialog in enumerate(dialogs or []):
        if not isinstance(dialog, dict):
            continue
        call_speaker = dialog.get("speaker", "")
        call_text = dialog.get("text")
        if not call_speaker or not isinstance(call_text, str):
            continue
        if quote not in call_text:
            continue
        if str(call_speaker) == target:
            continue
        window_end = min(idx + 1 + SpeakerInferencer._CALL_RESPONSE_WINDOW, len(dialogs))
        for follow in dialogs[idx + 1: window_end]:
            if not isinstance(follow, dict):
                continue
            follow_text = follow.get("text")
            if isinstance(follow_text, str) and follow_text.strip():
                if str(follow.get("speaker", "")) == target:
                    return {
                        "source_speaker": str(call_speaker),
                        "segment_index": idx,
                        "full_scan": True,
                    }
                # 首个发言段不是目标（插话/转述/自答）：该呼叫段不成立，
                # 继续找下一个含 quote 的候选段。
                break
    return None


def find_corroboration_cache_entry(
    evidence_type: str,
    quote: str,
    corroboration_entries: Optional[List[Dict]],
) -> Optional[Dict]:
    """dialog_address 的 quote 是否命中采样阶段收集的旁证缓存条目。"""
    if evidence_type != "dialog_address":
        return None
    return next(
        (
            entry
            for entry in (corroboration_entries or [])
            if isinstance(entry, dict) and quote in (entry.get("text") or "")
        ),
        None,
    )


def build_corroboration_meta(entry: Optional[Dict]) -> Optional[Dict]:
    """把旁证缓存条目转成 verified 候选携带的 corroboration 元数据。"""
    if entry is None:
        return None
    return {
        "source_speaker": str(entry.get("speaker", "")),
        "segment_index": entry.get("index"),
        "quote_time": entry.get("time"),
    }


def resolve_dialog_address_corroboration(
    evidence_type: str,
    quote: str,
    corroboration_entries: Optional[List[Dict]],
    full_dialogs: Optional[List[Dict]],
    target_speaker: str,
) -> Optional[Dict]:
    """dialog_address 的旁证解析：先查采样阶段收集的旁证缓存，miss 时做
    全量严格呼叫-回应回查。非 dialog_address 或两级都未命中返回 None。"""
    if evidence_type != "dialog_address":
        return None
    entry = find_corroboration_cache_entry(evidence_type, quote, corroboration_entries)
    if entry is not None:
        return build_corroboration_meta(entry)
    return verify_call_response_full_scan(quote, full_dialogs, target_speaker)


def _verified_static_candidates(entry: Any) -> List[Dict]:
    """该说话人核对通过的静态候选（标题专场名 / 作者署名）。"""
    if not isinstance(entry, dict):
        return []
    verified = entry.get("verified_candidates")
    if not isinstance(verified, list):
        return []
    return [
        candidate
        for candidate in verified
        if isinstance(candidate, dict)
        and candidate.get("evidence_type") in ("title_credit", "author_host")
        and isinstance(candidate.get("name"), str)
        and candidate["name"].strip()
    ]


def _adopted_name_bag(entry: Any, display_name: Any) -> set:
    """单个说话人解析出的全部名字（casefold）：核对候选名 + 无标注的纯名。"""
    names = set()
    if isinstance(display_name, str) and display_name.strip() and "｜" not in display_name:
        names.add(display_name.strip().casefold())
    verified = entry.get("verified_candidates") if isinstance(entry, dict) else None
    for candidate in verified or []:
        if isinstance(candidate, dict) and isinstance(candidate.get("name"), str):
            names.add(candidate["name"].strip().casefold())
    return names


def _dominant_speaker(dialogs: List[Dict]) -> Optional[Tuple[str, Dict[str, int]]]:
    """选出唯一主导说话人（占比 ≥45%、条数 ≥ 第二名 2 倍、总发言人 ≥2）。

    返回 (speaker, counts)；条件不成立返回 None。
    """
    from .speaker_duo_inference import _speaker_counts

    counts = _speaker_counts(dialogs)
    ranked = sorted(counts.items(), key=lambda kv: -kv[1])
    if len(ranked) < 2 or not sum(counts.values()):
        return None
    dom, dom_count = ranked[0]
    if dom_count / sum(counts.values()) < SOLO_HOST_MIN_SHARE:
        return None
    if dom_count < 2 * ranked[1][1]:
        return None
    return dom, counts


def apply_solo_host_metadata(
    result: Dict,
    dialogs: List[Dict],
    title: str,
    speakers: List[str],
    roles: Optional[Dict],
) -> Dict:
    """「单主播主导 + 多连麦者」推测通路：唯一主导说话人是 host、恰有一个
    核对通过的静态候选名时，采用为 medium 档（solo_host_metadata）。

    现行 duo 通路要求恰好两个对等的主要说话人；直播/多人连麦形态里经常是
    一人绝对主导。本通路的前提全部程序核对，任何一条不成立整条关闭：
    - 存在唯一主导说话人（发言占比 ≥45%、≥ 第二名 2 倍、总发言人 ≥2）；
    - 该说话人尚未被现行规则采用（applied=False）；
    - LLM 给它的角色是 host；
    - 它有核对通过的静态候选，名字 casefold 去重后恰好 1 个；
    - 名字来自标题 @账号 时，标题中除该账号外无其他 @ 提及
      （复用 duo 通路的 _is_account_named/_extra_at_mentions）；
    - 名字不与本视频其他已采用说话人撞名（casefold）。
    """
    if not isinstance(result, dict):
        return result
    mapping = result.get("mapping")
    meta = result.get("meta")
    if not isinstance(mapping, dict) or not isinstance(meta, dict):
        return result
    dominant = _dominant_speaker(dialogs)
    if dominant is None:
        return result
    dom, _counts = dominant
    if dom not in meta or dom not in speakers:
        return result
    entry = meta[dom]
    if not isinstance(entry, dict) or entry.get("applied"):
        return result
    given_roles = {str(key): value for key, value in (roles or {}).items()}
    if given_roles.get(dom) != "host":
        return result
    candidates = _verified_static_candidates(entry)
    names = {candidate["name"].strip().casefold() for candidate in candidates}
    if len(names) != 1:
        return result
    candidate = candidates[0]
    name = candidate["name"].strip()
    if name.casefold() in _adopted_name_bag_of_others(meta, mapping, dom):
        return result
    from .speaker_duo_inference import _extra_at_mentions, _is_account_named

    if (
        candidate.get("evidence_type") == "title_credit"
        and _is_account_named(candidate)
        and _extra_at_mentions(title, name) >= 1
    ):
        return result
    from .speaker_inferencer import SpeakerInferencer

    marker = _TIER_MARKERS[candidate["evidence_type"]]
    mapping[dom] = f"{SpeakerInferencer._build_fallback_label(dom, speakers)}｜{marker}:{name}"
    entry["applied"] = True
    entry["evidence_tier"] = SOLO_HOST_EVIDENCE_TIER
    entry["role"] = "host"
    entry.pop("rejection_reason", None)
    low_confidence = result.get("low_confidence")
    if isinstance(low_confidence, list) and dom in low_confidence:
        low_confidence.remove(dom)
    return result


def _adopted_name_bag_of_others(meta: Dict, mapping: Dict, exclude: str) -> set:
    """除 exclude 外所有已采用说话人的名字集合（撞名检查用）。"""
    names: set = set()
    for label, entry in meta.items():
        if label == exclude or not isinstance(entry, dict):
            continue
        if not entry.get("applied"):
            continue
        names |= _adopted_name_bag(entry, mapping.get(label))
    return names


def apply_duo_roster_exclusion(
    result: Dict,
    dialogs: List[Dict],
    title: str,
    speakers: List[str],
) -> Dict:
    """「双人简介名单排除法」通路：两个主要说话人、一人已被对话称呼采用
    （high 档），简介名单去重后恰好 2 人且其中 1 人精确锚定已采用者时，
    剩下唯一 1 人归属未定名者，采用为 medium 档（duo_roster_exclusion）。

    名单人数 ≠2、无法精确锚定已定名者、或剩名与其他已采用者撞名时关闭。
    """
    if not isinstance(result, dict):
        return result
    mapping = result.get("mapping")
    meta = result.get("meta")
    if not isinstance(mapping, dict) or not isinstance(meta, dict):
        return result
    from .speaker_duo_inference import select_primary_speakers

    primary = select_primary_speakers(dialogs, speakers)
    if len(primary) != 2:
        return result

    def _has_dialog_evidence(entry: Any) -> bool:
        return (
            isinstance(entry, dict)
            and entry.get("applied")
            and any(
                isinstance(candidate, dict)
                and candidate.get("evidence_type") == "dialog_address"
                for candidate in entry.get("verified_candidates") or []
            )
        )

    adopted = [s for s in primary if _has_dialog_evidence(meta.get(s))]
    unapplied = [s for s in primary if not (meta.get(s) or {}).get("applied")]
    if len(adopted) != 1 or len(unapplied) != 1:
        return result
    target = unapplied[0]
    roster_raw_by: Dict[str, List[str]] = {}
    roster_folded_by: Dict[str, set] = {}
    for label, entry in meta.items():
        verified = entry.get("verified_candidates") if isinstance(entry, dict) else None
        raw_names = [
            candidate["name"].strip()
            for candidate in verified or []
            if isinstance(candidate, dict)
            and candidate.get("evidence_type") == "description_roster"
            and isinstance(candidate.get("name"), str)
            and candidate["name"].strip()
        ]
        roster_raw_by[label] = raw_names
        roster_folded_by[label] = {name.casefold() for name in raw_names}
    target_folded = roster_folded_by.get(target, set())
    all_roster: set = set()
    for folded in roster_folded_by.values():
        all_roster |= folded
    if len(target_folded) != 1 or len(all_roster) != 2 or not target_folded <= all_roster:
        return result
    anchored = all_roster - target_folded
    adopted_names = _adopted_name_bag(meta.get(adopted[0]), mapping.get(adopted[0]))
    if len(anchored) != 1 or not anchored <= adopted_names:
        return result
    target_name = roster_raw_by[target][0]
    target_folded_name = next(iter(target_folded))
    if target_folded_name in _adopted_name_bag_of_others(meta, mapping, target):
        return result
    from .speaker_inferencer import SpeakerInferencer

    mapping[target] = (
        f"{SpeakerInferencer._build_fallback_label(target, speakers)}"
        f"｜{_TIER_MARKERS['description_roster']}:{target_name}"
    )
    entry = meta[target]
    entry["applied"] = True
    entry["evidence_tier"] = DUO_ROSTER_EVIDENCE_TIER
    entry.pop("rejection_reason", None)
    low_confidence = result.get("low_confidence")
    if isinstance(low_confidence, list) and target in low_confidence:
        low_confidence.remove(target)
    return result


def apply_name_conflict_guard(result: Dict) -> Dict:
    """同视频撞名保护统一收口（所有命名通路结束后执行）。

    不同说话人解析出相同名字（casefold）时：证据档位高者（high > medium）
    保留，低档回退占位符；同级冲突双方均回退占位符。实现按档位分组后再
    逐级放行，结果与遍历顺序无关。
    """
    if not isinstance(result, dict):
        return result
    mapping = result.get("mapping")
    meta = result.get("meta")
    if not isinstance(mapping, dict) or not isinstance(meta, dict):
        return result

    def _tier_rank(entry: Dict) -> int:
        # high（证据闸门直接采用）= 0，medium（推测通路）= 1。
        return 0 if not entry.get("evidence_tier") else 1

    def _revert(speaker: str) -> None:
        from .speaker_inferencer import SpeakerInferencer

        mapping[speaker] = SpeakerInferencer._build_fallback_label(speaker, list(meta))
        entry = meta[speaker]
        entry["applied"] = False
        entry.pop("evidence_tier", None)
        entry["rejection_reason"] = "name_conflict_deduplicated"
        entry.pop("role", None)
        low_confidence = result.get("low_confidence")
        if isinstance(low_confidence, list) and speaker not in low_confidence:
            low_confidence.append(speaker)

    applied = sorted(
        (label for label, entry in meta.items() if isinstance(entry, dict) and entry.get("applied")),
        key=lambda label: (_tier_rank(meta[label]), str(label)),
    )
    bags = {
        label: _adopted_name_bag(meta[label], mapping.get(label)) for label in applied
    }
    highs = [label for label in applied if _tier_rank(meta[label]) == 0]
    mediums = [label for label in applied if _tier_rank(meta[label]) == 1]

    # 同级冲突双方均回退：先按两两名字交集预计算冲突集（与遍历顺序无关），
    # 再统一回退；未参与冲突的高档名字进 protected，供低档撞名检查。
    conflicted: set = set()
    for pos, label in enumerate(highs):
        for other in highs[pos + 1:]:
            if bags[label] & bags[other]:
                conflicted.add(label)
                conflicted.add(other)
    protected: set = set()
    for label in highs:
        if label not in conflicted:
            protected |= bags[label]
    for pos, label in enumerate(mediums):
        if bags[label] & protected:
            conflicted.add(label)
        for other in mediums[pos + 1:]:
            if bags[label] & bags[other]:
                conflicted.add(label)
                conflicted.add(other)
    for label in conflicted:
        _revert(label)
    return result


def finalize_speaker_naming(
    result: Dict,
    dialogs: List[Dict],
    title: str,
    speakers: List[str],
    roles: Optional[Dict],
) -> Dict:
    """命名收尾固定管线：既有 duo 通路 → solo_host → duo_roster → 撞名
    收口 → 证据档位补齐。

    speaker_inferencer.infer() 的唯一接线入口（该文件行数零余量，五步编排
    收进本函数；测试也从这里出发做通路组合的对抗验证）。所有子步骤原地
    修改后返回同一份 result。
    """
    from .speaker_confidence_level import assign_confidence_levels
    from .speaker_duo_inference import apply_duo_metadata_roles

    result = apply_duo_metadata_roles(result, dialogs, title, speakers, roles)
    result = apply_solo_host_metadata(result, dialogs, title, speakers, roles)
    result = apply_duo_roster_exclusion(result, dialogs, title, speakers)
    result = apply_name_conflict_guard(result)
    return assign_confidence_levels(result)
