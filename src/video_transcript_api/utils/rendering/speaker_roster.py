"""说话人总览条（Speaker Roster）与主角优先配色。

dialog_renderer.py 已满行数软上限（828/828），本模块承载结构化渲染的
新增逻辑：
- 按发言段数降序把 8 色主色板分配给前 8 位主要说话人，第 9 位及以后的
  边缘碎片说话人统一低饱和中性灰，避免 10+ 说话人撞色；高亮与配色统一
  按 speaker_id 索引（缺失时降级展示名）。
- 结构化多人对话（说话人数 >= 2）顶部构建说话人总览条：彩色圆点、短名、
  发言段占比与档位徽章，完整依据收进悬停 title；过多边缘碎片收口为
  「其余 N 位」。点击高亮的交互由页面脚本完成；data-copy-exclude 保证
  「复制正文」不会把总览控件文字带进剪贴板。
"""

import html
from typing import Any, Dict, List, Optional, Tuple

from ...i18n import t
from .speaker_level_badge import speaker_identity_for_meta

EDGE_SPEAKER_COLOR = "#64748B"
MAX_MAIN_SPEAKERS = 8
MAIN_PALETTE = [
    "#3B82F6",  # 现代蓝
    "#10B981",  # 翡翠绿
    "#8B5CF6",  # 紫罗兰
    "#F59E0B",  # 琥珀黄
    "#EF4444",  # 珊瑚红
    "#06B6D4",  # 天青色
    "#84CC16",  # 青柠绿
    "#F97316",  # 橙色
]


def speaker_key(dialog: Dict, display_speaker: Any) -> str:
    """高亮与配色的稳定 key：优先 speaker_id，缺失时降级展示名。"""
    speaker_id = dialog.get("speaker_id")
    if isinstance(speaker_id, str) and speaker_id.strip():
        return speaker_id.strip()
    if display_speaker not in (None, ""):
        return str(display_speaker)
    speaker = dialog.get("speaker")
    return str(speaker) if speaker not in (None, "") else ""


def _display_speaker(dialog: Dict, segment_overrides: Dict) -> str:
    segment_id = dialog.get("segment_id")
    override = segment_overrides.get(segment_id) if segment_id else None
    if isinstance(override, dict) and override.get("name"):
        return str(override.get("name"))
    speaker = dialog.get("speaker")
    return str(speaker) if speaker not in (None, "") else ""


def assign_speaker_colors(
    dialogs: List[Dict], display_speakers: List[Any]
) -> Dict[str, str]:
    """按发言段数降序分配颜色：前 8 位主色板，其余统一中性灰。

    段数并列时按首次出现顺序，保证同一产物渲染结果确定。
    """
    counts: Dict[str, int] = {}
    first_seen: Dict[str, int] = {}
    for index, (dialog, display) in enumerate(zip(dialogs, display_speakers)):
        key = speaker_key(dialog, display)
        if not key:
            continue
        counts[key] = counts.get(key, 0) + 1
        first_seen.setdefault(key, index)
    ranked = sorted(counts, key=lambda key: (-counts[key], first_seen[key]))
    return {
        key: MAIN_PALETTE[rank] if rank < len(MAIN_PALETTE) else EDGE_SPEAKER_COLOR
        for rank, key in enumerate(ranked)
    }


def dialog_highlight_attrs(key: str, safe_key: str, color: str) -> str:
    """dialog-item 的高亮锚点属性片段；无说话人的段返回空串。"""
    if not key:
        return ""
    safe_color = html.escape(str(color), quote=True)
    return (
        f' data-speaker-key="{safe_key}"'
        f' style="--speaker-color: {safe_color};"'
    )


def _roster_pill(
    key: str,
    entry: Dict[str, Any],
    speaker_meta: Any,
    total_segments: int,
) -> str:
    identity = speaker_identity_for_meta(
        speaker_meta, entry["dialog"], entry["display"], entry["override"]
    )
    label = identity["label"] if identity else str(entry["display"])
    level = identity["level"] if identity else None
    title = identity["title"] if identity else ""
    override_status = str((entry["override"] or {}).get("status") or "").lower()
    pct = round(entry["count"] * 100 / total_segments) if total_segments else 0
    safe_key = html.escape(key, quote=True)
    safe_color = html.escape(str(entry["color"]), quote=True)
    title_attr = f' title="{html.escape(title, quote=True)}"' if title else ""

    badge = ""
    if override_status in {"confirmed", "suspect"}:
        status_text = (
            t("render.speaker.confirmed")
            if override_status == "confirmed"
            else t("render.speaker.suspect")
        )
        badge = (
            f'<span class="speaker-override-status speaker-override-{override_status}" '
            f'data-override-status="{override_status}">{status_text}</span>'
        )
    elif level == "medium":
        badge = (
            '<span class="speaker-status-badge speaker-level-badge" '
            'data-speaker-level="medium">'
            + t("render.speaker.level.medium")
            + "</span>"
        )

    return (
        f'<button type="button" class="roster-pill" data-speaker-key="{safe_key}"'
        f'{title_attr} aria-pressed="false" style="--speaker-color: {safe_color};">'
        f'<span class="roster-dot" aria-hidden="true"></span>'
        f'<span class="roster-name">{html.escape(label)}</span>'
        f'<span class="roster-share">{pct}%</span>{badge}</button>'
    )


def build_speaker_roster(
    dialogs: List[Dict],
    display_speakers: List[Any],
    speaker_meta: Any,
    segment_overrides: Dict,
) -> str:
    """结构化多人对话（说话人数 >= 2）的顶部总览条；单人返回空串。

    展示前 8 位主要说话人（按发言段数降序），其余边缘碎片收口为
    「其余 N 位」的纯展示胶囊（首版总览条只做点击高亮，不做隐藏筛选）。
    """
    if not isinstance(segment_overrides, dict):
        segment_overrides = {}
    aggregate: Dict[str, Dict[str, Any]] = {}
    total_segments = 0
    for dialog, display in zip(dialogs, display_speakers):
        key = speaker_key(dialog, display)
        if not key:
            continue
        total_segments += 1
        entry = aggregate.get(key)
        if entry is None:
            segment_id = dialog.get("segment_id")
            override = segment_overrides.get(segment_id) if segment_id else None
            if not isinstance(override, dict):
                override = None
            entry = {
                "count": 0,
                "dialog": dialog,
                "display": display,
                "override": override,
            }
            aggregate[key] = entry
        entry["count"] += 1
    if len(aggregate) < 2:
        return ""
    colors = assign_speaker_colors(dialogs, display_speakers)
    for key, entry in aggregate.items():
        entry["color"] = colors.get(key, EDGE_SPEAKER_COLOR)
    # Python 排序稳定：段数并列时保持首次出现（dict 插入）顺序。
    ordered = sorted(aggregate, key=lambda key: -aggregate[key]["count"])
    pills = "".join(
        _roster_pill(key, aggregate[key], speaker_meta, total_segments)
        for key in ordered[:MAX_MAIN_SPEAKERS]
    )
    more_html = ""
    rest = ordered[MAX_MAIN_SPEAKERS:]
    if rest:
        rest_count = sum(aggregate[key]["count"] for key in rest)
        rest_pct = round(rest_count * 100 / total_segments) if total_segments else 0
        more_html = (
            f'<span class="roster-more">{html.escape(t("render.speaker.roster.more", n=len(rest)))}'
            f" · {rest_pct}%</span>"
        )
    roster_label = t("render.speaker.roster.label")
    all_label = html.escape(t("render.speaker.roster.all"), quote=True)
    return (
        '<div class="speaker-roster" data-copy-exclude="true" role="group" '
        f'aria-label="{html.escape(roster_label, quote=True)}">'
        f'<span class="speaker-roster-title">{html.escape(roster_label)}</span>'
        + pills
        + more_html
        + (
            '<button type="button" class="roster-pill roster-all" '
            f'data-roster-all="true" aria-pressed="false">{all_label}</button>'
        )
        + "</div>"
    )


def prepare_render_context(
    dialogs: List[Dict],
    segment_overrides: Any,
    speaker_meta: Any,
    fallback_color: str,
) -> Tuple[List[Tuple[str, str, str, str]], str]:
    """结构化渲染一站式预处理，避免渲染循环内重复解析。

    返回 (contexts, roster_html)；contexts[i] = (display_speaker, key,
    color, safe_key) 与 dialogs 对齐，供 dialog_renderer 循环直接解包。
    """
    if not isinstance(segment_overrides, dict):
        segment_overrides = {}
    display_speakers = [
        _display_speaker(dialog, segment_overrides) for dialog in dialogs
    ]
    colors = assign_speaker_colors(dialogs, display_speakers)
    contexts: List[Tuple[str, str, str, str]] = []
    for dialog, display in zip(dialogs, display_speakers):
        key = speaker_key(dialog, display)
        color = colors.get(key, fallback_color)
        contexts.append((display, key, color, html.escape(key, quote=True)))
    roster_html = build_speaker_roster(
        dialogs, display_speakers, speaker_meta, segment_overrides
    )
    return contexts, roster_html
