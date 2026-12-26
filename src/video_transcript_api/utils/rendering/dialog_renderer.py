import html
import re
import json
import os
from typing import List, Dict, Optional, Any
from ...transcriber.segments import parse_time_to_seconds
from ...transcriber.paragraphize import _smart_join
from ..logging import setup_logger
from ...i18n import t
from . import speaker_roster
from .speaker_level_badge import render_speaker_tag

logger = setup_logger("dialog_renderer")

_HTML_ENTITY_END_RE = re.compile(
    r"&(?:#[0-9]+|#[xX][0-9A-Fa-f]+|[A-Za-z][A-Za-z0-9]*);$"
)
_URL_SPAN_RE = re.compile(
    r'(?:https?://|www\.)[^\s<>()\[\]{}"\'\u3000\uff0c\u3002\uff1b\uff1a\uff01\uff1f]+'
)

class DialogRenderer:
    """
    对话内容渲染器
    支持两种模式：
    1. 多人对话模式：自动检测说话人，应用对话样式
    2. 普通文本模式：无说话人识别，使用常规样式
    """

    # 现代美观的说话人颜色系统
    SPEAKER_COLORS = [
        "#3B82F6",  # 现代蓝
        "#10B981",  # 翡翠绿
        "#8B5CF6",  # 紫罗兰
        "#F59E0B",  # 琥珀黄
        "#EF4444",  # 珊瑚红
        "#06B6D4",  # 天青色
        "#84CC16",  # 青柠绿
        "#F97316",  # 橙色
    ]

    def __init__(self):
        """初始化对话渲染器"""
        # 说话人检测的正则模式
        self.speaker_patterns = [
            r"^([^：:]+)[：:](.+)$",  # 标准格式：姓名：内容
            r"^([^：:]+)说[：:](.+)$",  # 变体格式：姓名说：内容
        ]

    def detect_dialog_mode(self, text: str) -> bool:
        """
        检测文本是否为多人对话格式

        Args:
            text: 输入文本

        Returns:
            bool: True表示多人对话，False表示普通文本
        """
        if not text or not isinstance(text, str):
            return False

        lines = [line.strip() for line in text.split("\n") if line.strip()]

        if len(lines) < 2:
            return False

        # 检测包含说话人标识的行数
        dialog_lines = 0
        speakers = set()

        for line in lines:
            for pattern in self.speaker_patterns:
                match = re.match(pattern, line)
                if match:
                    speaker_name = match.group(1).strip()
                    if speaker_name and len(speaker_name) <= 20:  # 合理的姓名长度限制
                        speakers.add(speaker_name)
                        dialog_lines += 1
                        break

        # 判断标准：
        # 1. 至少有2个不同的说话人
        # 2. 至少30%的行包含说话人标识
        return len(speakers) >= 2 and dialog_lines >= max(2, len(lines) * 0.3)

    def parse_dialog_content(self, text: str) -> List[Dict[str, str]]:
        """
        解析多人对话内容

        Args:
            text: 对话文本

        Returns:
            List[Dict]: 解析后的对话列表，每个元素包含speaker和content
        """
        if not text:
            return []

        lines = text.split("\n")
        dialogs = []
        current_speaker = None
        current_content = []

        for line in lines:
            line = line.strip()
            if not line:
                if current_content:
                    current_content.append("")  # 保持空行
                continue

            # 尝试匹配说话人模式
            speaker_match = None
            for pattern in self.speaker_patterns:
                match = re.match(pattern, line)
                if match:
                    speaker_match = match
                    break

            if speaker_match:
                # 保存前一个说话人的内容
                if current_speaker and current_content:
                    content = "\n".join(current_content).strip()
                    if content:
                        dialogs.append({"speaker": current_speaker, "content": content})
                # 开始新的说话人
                current_speaker = speaker_match.group(1).strip()
                current_content = [speaker_match.group(2).strip()]
            else:
                # 继续当前说话人的内容
                if current_speaker:
                    current_content.append(line)
                else:
                    # 没有说话人的内容，作为第一个说话人处理
                    if not dialogs:
                        current_speaker = "内容"  # 默认说话人
                        current_content = [line]

        # 保存最后一个说话人的内容
        if current_speaker and current_content:
            content = "\n".join(current_content).strip()
            if content:
                dialogs.append({"speaker": current_speaker, "content": content})

        return dialogs

    def get_speaker_color(self, speaker: str, speaker_list: List[str]) -> str:
        """
        获取说话人的颜色

        Args:
            speaker: 说话人姓名
            speaker_list: 所有说话人列表

        Returns:
            str: 十六进制颜色代码
        """
        try:
            index = speaker_list.index(speaker)
            return self.SPEAKER_COLORS[index % len(self.SPEAKER_COLORS)]
        except ValueError:
            return self.SPEAKER_COLORS[0]  # 默认颜色

    def smart_paragraph_split(self, text: str) -> str:
        """
        智能分段，通过中英文标点符号自动分段

        Args:
            text: 输入文本

        Returns:
            str: 分段后的文本
        """
        if not text or len(text) < 100:  # 短文本无需分段
            return text

        # 中英文句号、问号、感叹号等结束符号
        sentence_endings = ["。", "！", "？", ".", "!", "?"]
        # 逗号、分号等暂停符号（用于较长句子的断点）
        pause_marks = ["，", "；", ",", ";"]

        # 预计算 URL 区间（去掉尾部句末 '.'），以完整保护国际化域名与路径
        url_spans = []
        for match in _URL_SPAN_RE.finditer(text):
            end = match.end()
            while end > match.start() and text[end - 1] == ".":
                end -= 1
            if end > match.start():
                url_spans.append((match.start(), end))

        # 分割成句子，记录 (sentence, followed_by_space) 以保留原文句间空白
        sentences = []
        current_sentence = ""

        i = 0
        while i < len(text):
            char = text[i]
            current_sentence += char

            # 检查是否是句子结束符
            if char in sentence_endings:
                # 保护 URL 区间（含国际化域名）、省略号内部点、小数点与裸域名/文件名（右侧限定 ASCII 小写或数字，避免吞掉无空格英文句界）
                if char == "." and (
                    any(start <= i < end for start, end in url_spans)
                    or (i + 1 < len(text) and text[i + 1] == ".")
                    or (
                        i > 0
                        and i + 1 < len(text)
                        and (
                            (text[i - 1].isdigit() and text[i + 1].isdigit())
                            or (
                                text[i - 1].isalnum()
                                and text[i + 1].isascii()
                                and (text[i + 1].islower() or text[i + 1].isdigit())
                            )
                        )
                    )
                ):
                    i += 1
                    continue
                # 检查下一个字符是否是引号、括号等
                next_chars = text[i + 1 : i + 3] if i + 1 < len(text) else ""
                if not next_chars or not any(c in '"（）】"' for c in next_chars):
                    sentence = current_sentence.strip()
                    if sentence:
                        followed_by_space = i + 1 < len(text) and text[i + 1].isspace()
                        sentences.append((sentence, followed_by_space))
                    current_sentence = ""
            # 对于很长的句子，在逗号等处强制断句（跳过结束字面 HTML 实体的分号）
            elif char in pause_marks and len(current_sentence) > 80:
                if not (char == ";" and _HTML_ENTITY_END_RE.search(current_sentence)):
                    sentence = current_sentence.strip()
                    if sentence:
                        followed_by_space = i + 1 < len(text) and text[i + 1].isspace()
                        sentences.append((sentence, followed_by_space))
                    current_sentence = ""

            i += 1

        # 添加最后的未完成句子
        if current_sentence.strip():
            sentences.append((current_sentence.strip(), False))

        def _join_paragraph(items):
            out = items[0][0]
            prev_spaced = items[0][1]
            for sent, followed_by_space in items[1:]:
                if prev_spaced:
                    out = f"{out} {sent}"
                else:
                    out = _smart_join([out, sent])
                prev_spaced = followed_by_space
            return out.strip()

        # 将句子组合成段落（2-4个句子为一段）
        paragraphs = []
        current_paragraph = []
        current_length = 0

        for sentence, followed_by_space in sentences:
            current_paragraph.append((sentence, followed_by_space))
            current_length += len(sentence)

            # 条件：达到2-4个句子且长度合适，或者单个句子太长
            if (
                (len(current_paragraph) >= 2 and current_length > 120)
                or (len(current_paragraph) >= 4)
                or (len(sentence) > 150)
            ):  # 单个长句独立成段
                paragraphs.append(_join_paragraph(current_paragraph))
                current_paragraph = []
                current_length = 0

        # 添加剩余的句子
        if current_paragraph:
            paragraphs.append(_join_paragraph(current_paragraph))

        return "\n\n".join(paragraphs)

    def render_dialog_html(self, text: str) -> str:
        """
        渲染对话为HTML格式

        Args:
            text: 输入文本

        Returns:
            str: 渲染后的HTML
        """
        try:
            # 检测是否为对话模式
            is_dialog = self.detect_dialog_mode(text)

            if not is_dialog:
                # 普通文本模式，使用常规段落样式
                return self._render_normal_text(text)

            # 多人对话模式
            dialogs = self.parse_dialog_content(text)
            if not dialogs:
                return self._render_normal_text(text)

            # 按发言段数的主角优先配色（无 speaker_id，降级按展示名）
            colors = speaker_roster.assign_speaker_colors(
                dialogs, [d["speaker"] for d in dialogs]
            )

            html_parts = ['<div class="dialog-container">']

            for dialog in dialogs:
                speaker = dialog["speaker"]
                content = dialog.get("text", dialog.get("content", ""))
                color = colors.get(speaker, self.SPEAKER_COLORS[0])

                # 安全转义：说话人标签先转义；正文在未转义原文上分段后再转义防 XSS
                safe_speaker = html.escape(speaker)
                smart_content = self.smart_paragraph_split(content)
                safe_content = html.escape(smart_content)

                # 处理内容中的换行，为段落间增加特殊样式类
                content_html = safe_content.replace(
                    "\n\n", '</p><p class="paragraph-break">'
                ).replace("\n", "<br>")
                if content_html and not content_html.startswith("<p>"):
                    content_html = f"<p>{content_html}</p>"

                html_parts.append(f"""
                <div class="dialog-item" data-speaker-key="{safe_speaker}" style="--speaker-color: {color};">
                    <div class="speaker-tag">
                        <span class="speaker-dot" aria-hidden="true"></span>
                        {safe_speaker}
                    </div>
                    <div class="dialog-content">
                        {content_html}
                    </div>
                </div>
                """)

            html_parts.append("</div>")

            return "\n".join(html_parts)

        except Exception as e:
            logger.error(f"对话渲染失败: {e}")
            return self._render_normal_text(text)

    def _render_normal_text(self, text: str) -> str:
        """
        渲染普通文本，支持Markdown格式

        Args:
            text: 文本内容

        Returns:
            str: HTML格式的文本
        """
        if not text:
            return ""

        # 尝试使用Markdown渲染
        try:
            from .markdown_renderer import render_markdown_to_html

            html_result = render_markdown_to_html(text)
            # 如果markdown渲染成功且包含了表格等元素，直接返回
            if html_result and (
                "<table>" in html_result
                or "<h1>" in html_result
                or "<h2>" in html_result
                or "<ul>" in html_result
                or "<ol>" in html_result
                or "<blockquote>" in html_result
                or "<pre>" in html_result
            ):
                logger.debug("使用Markdown渲染成功，发现结构化内容")
                return html_result
        except Exception as e:
            logger.warning(f"Markdown渲染失败，降级到普通文本处理: {e}")

        # 降级到简单的段落处理（转义防 XSS）
        safe_text = html.escape(text)
        paragraphs = safe_text.split("\n\n")
        html_parts = []

        for paragraph in paragraphs:
            paragraph = paragraph.strip()
            if paragraph:
                # 处理单个换行为<br>，双换行为段落分隔
                paragraph_html = paragraph.replace("\n", "<br>")
                html_parts.append(f"<p>{paragraph_html}</p>")

        if html_parts:
            return "\n".join(html_parts)
        else:
            return f"<p>{safe_text.replace(chr(10), '<br>')}</p>"

    @staticmethod
    def _is_plain_structured_artifact(processed_file: str) -> bool:
        """llm_processed.json 是否为 plain 源结构化产物（provenance mode=="plain_structured"）

        FunASR 产物无顶层 mode 键，返回 False。解析失败保守返回 False——
        维持旧行为选 structured，由下游统一的 fallback 逻辑处理。
        """
        try:
            with open(processed_file, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return False
        return isinstance(data, dict) and data.get("mode") == "plain_structured"

    def _get_optimal_rendering_strategy(
        self, cache_dir: str, plain_structured_enabled: bool = False
    ) -> str:
        """
        根据缓存目录选择最优渲染策略
        简化为 3 种策略：structured（FunASR V2）, capswriter_long_text（CapsWriter）, normal（fallback）

        Args:
            cache_dir: 缓存目录路径
            plain_structured_enabled: llm.structured_calibration_for_plain 开关值。
                开关关（默认）时忽略 plain 源结构化产物（mode=="plain_structured"），
                走原 plain 渲染；FunASR 产物（无 mode 键）不受任何影响。

        Returns:
            str: 渲染策略 (structured/capswriter_long_text/normal)
        """
        logger.info(f"开始选择渲染策略，缓存目录: {cache_dir}")

        # 策略1: structured - FunASR V2（最优）
        processed_file = os.path.join(cache_dir, "llm_processed.json")
        if os.path.exists(processed_file):
            if not plain_structured_enabled and self._is_plain_structured_artifact(
                processed_file
            ):
                logger.info(
                    "  [Strategy] skip 'structured' - plain_structured artifact gated off"
                )
            else:
                logger.info(
                    "  [Strategy] 'structured' - Structured rendering based on llm_processed.json"
                )
                return "structured"

        # 策略2: capswriter_long_text - CapsWriter（无版本，直接使用长文本分段）
        if os.path.exists(os.path.join(cache_dir, "transcript_capswriter.txt")):
            logger.info(
                "  [Strategy] 'capswriter_long_text' - CapsWriter long text rendering"
            )
            return "capswriter_long_text"

        # 策略3: normal - fallback
        logger.warning(
            "  [Strategy] 'normal' - Normal text rendering (fallback - no cache found)"
        )
        return "normal"

    def _render_from_structured_data(
        self,
        cache_dir: str,
        chapters: Optional[List[Dict]] = None,
        *,
        structured_data: Optional[Dict[str, Any]] = None,
    ) -> str:
        """从结构化数据渲染 - 最优路径

        Args:
            cache_dir: 缓存目录路径
            chapters: 可选的章节视图数据（views.py 已判好 jump_ok）。
                仅 jump_ok 且 start_seg 落在某段 dlg_index 上的章节会在该段
                前插入 .chapter-anchor 内嵌章节头。
            structured_data: 可选，resolver 已选定的结构化产物；提供时直接使用，
                不再从磁盘重读 llm_processed.json。
        """
        try:
            if structured_data is None:
                structured_file = os.path.join(cache_dir, "llm_processed.json")

                with open(structured_file, "r", encoding="utf-8") as f:
                    structured_data = json.load(f)

            # 检查数据格式
            if "dialogs" not in structured_data:
                raise ValueError("结构化数据格式不正确")

            dialogs = structured_data["dialogs"]
            speaker_mapping = structured_data.get("speaker_mapping", {})
            segment_overrides = structured_data.get("segment_overrides", {})
            if not isinstance(segment_overrides, dict):
                segment_overrides = {}
            speaker_risk_flags = structured_data.get("speaker_risk_flags", [])
            speaker_meta = structured_data.get("speaker_inference_meta")
            if not speaker_meta:
                speaker_meta = structured_data.get("speaker_inference", {})

            # Per-dialog display/key/color prepared once; roster built here too.
            contexts, roster_html = speaker_roster.prepare_render_context(
                dialogs, segment_overrides, speaker_meta, self.SPEAKER_COLORS[0]
            )

            # 内嵌章节头：只收 jump_ok 章节；idx 落入 dialogs 直接定位，
            # 若源为未合并 segments 导致 start_seg 越界，则按 start_time 对齐并保留多章同段顺序。
            chapter_anchors: Dict[int, List[Dict]] = {}
            if chapters and dialogs:
                dialog_bounds = None
                for ch in chapters:
                    if not isinstance(ch, dict) or not ch.get("jump_ok"):
                        continue
                    raw_seg = ch.get("start_seg")
                    if raw_seg is None:
                        raw_seg = ch.get("start_segment_idx")
                    try:
                        seg = (
                            int(raw_seg)
                            if raw_seg is not None and not isinstance(raw_seg, bool)
                            else None
                        )
                    except (TypeError, ValueError):
                        seg = None
                    if dialog_bounds is None:
                        dialog_bounds = [
                            (
                                parse_time_to_seconds(d.get("start_time", d.get("start"))),
                                parse_time_to_seconds(d.get("end_time", d.get("end"))),
                            )
                            for d in dialogs
                        ]
                    ch_start = parse_time_to_seconds(ch.get("start_time"))
                    target_idx = None
                    if seg is not None and 0 <= seg < len(dialogs):
                        d_start, d_end = dialog_bounds[seg]
                        if (
                            ch_start is None or d_start is None or d_end is None
                            or d_start <= ch_start < d_end
                            or d_start == d_end == ch_start
                            or (seg == len(dialogs) - 1 and d_start <= ch_start <= d_end)
                        ):
                            target_idx = seg
                    if target_idx is None:
                        target_idx = _map_chapter_to_dialog_index(ch, seg, dialog_bounds)
                    if target_idx is not None:
                        chapter_anchors.setdefault(target_idx, []).append(ch)

            html_parts = [
                part for part in (roster_html, '<div class="dialog-container">') if part
            ]
            risk_flags = set(speaker_risk_flags)
            segmentation_warning = bool(
                risk_flags - {"low_confidence_cluster_dropped", "low_average_mapping_confidence"}
            )
            for kind, key, show in (
                ("segmentation", "render.speaker.risk_warning", segmentation_warning),
                ("names_unresolved", "render.speaker.names_unresolved", "low_confidence_cluster_dropped" in risk_flags),
            ):
                if show:
                    html_parts.append(
                        f'<div class="speaker-risk-warning" role="alert" data-speaker-risk="{kind}">{t(key)}</div>'
                    )
            is_plain_structured = structured_data.get("mode") == "plain_structured"

            # Keep dlg ids aligned with raw indexes consumed by chapter anchors.
            for dlg_index, dialog in enumerate(dialogs):
                segment_id = dialog.get("segment_id")
                override = segment_overrides.get(segment_id) if segment_id else None
                if not isinstance(override, dict):
                    override = None
                display_speaker, speaker_key, color, safe_key = contexts[dlg_index]
                content = dialog.get("text", dialog.get("content", ""))
                raw_content = (
                    content if isinstance(content, str) else str(content or "")
                )

                time_estimated = bool(dialog.get("time_estimated"))
                # 获取开始时间（展示用转义；属性同样转义）
                raw_start = dialog.get("start_time", "")
                if raw_start is None:
                    raw_start = ""
                start_time_attr = (
                    html.escape(str(raw_start), quote=True)
                    if raw_start != "" and not time_estimated
                    else ""
                )
                start_time_display = (
                    html.escape(str(raw_start)) if raw_start != "" else ""
                )
                if start_time_display and time_estimated:
                    time_display = (
                        f'<span class="time-tag time-tag-estimated" '
                        f'data-time-estimated="true">~{start_time_display}</span>'
                    )
                elif start_time_display:
                    time_display = f'<span class="time-tag">{start_time_display}</span>'
                else:
                    time_display = ""

                # plain_structured 已是上游分段产物，跳过二次拆段；其余在原文上分段后再转义防 XSS
                smart_content = (
                    raw_content
                    if is_plain_structured
                    else self.smart_paragraph_split(raw_content)
                )
                safe_content = html.escape(smart_content)

                # 处理内容中的换行，为段落间增加特殊样式类
                content_html = safe_content.replace(
                    "\n\n", '</p><p class="paragraph-break">'
                ).replace("\n", "<br>")
                if content_html and not content_html.startswith("<p>"):
                    content_html = f"<p>{content_html}</p>"

                # DOM ids follow raw indexes; segment IDs remain metadata for chapter jumps.
                item_attrs = (
                    f'id="dlg-{dlg_index}" class="dialog-item"'
                    f'{speaker_roster.dialog_highlight_attrs(speaker_key, safe_key, color)}'
                )
                if segment_id:
                    safe_segment_id = html.escape(str(segment_id), quote=True)
                    item_attrs += f' data-segment-id="{safe_segment_id}"'
                if start_time_attr:
                    item_attrs += f' data-start-time="{start_time_attr}"'
                elif time_estimated:
                    item_attrs += ' data-time-estimated="true"'

                # Insert all jumpable chapter headers mapped to this dialog before its markup.
                for ch in chapter_anchors.get(dlg_index, ()):
                    anchor_html = _render_chapter_anchor(ch)
                    if anchor_html:
                        html_parts.append(anchor_html)

                if display_speaker:
                    speaker_tag = render_speaker_tag(
                        speaker_meta, dialog, display_speaker, color, override
                    )
                    header_html = f"""
                    <div class="speaker-header">
                        {speaker_tag}
                        {time_display}
                    </div>
                    """
                else:
                    # No-speaker timeline blocks still get time + dlg anchor.
                    header_html = (
                        f'<div class="speaker-header">{time_display}</div>'
                        if time_display
                        else ""
                    )

                html_parts.append(f"""
                <div {item_attrs}>
                    {header_html}
                    <div class="dialog-content">
                        {content_html}
                    </div>
                </div>
                """)

            html_parts.append("</div>")

            return "\n".join(html_parts)

        except Exception as e:
            logger.error(f"结构化数据渲染失败 {cache_dir}: {e}")
            raise

    def _render_capswriter_long_text(
        self, cache_dir: str, fallback_text: Optional[str] = None
    ) -> str:
        """
        CapsWriter长文本渲染
        针对无说话人数据的纯文本转录，强制使用长文本分段逻辑

        Args:
            cache_dir: 缓存目录路径
            fallback_text: 降级文本内容

        Returns:
            str: 渲染后的HTML
        """
        try:
            logger.info(f"开始CapsWriter长文本渲染: {cache_dir}")

            # 文本优先级：校对文本 > 原始转录文本 > 降级文本
            text_content = None
            source_file = None

            # 优先使用校对文本（LLM处理后的文本质量更高）
            calibrated_file = os.path.join(cache_dir, "llm_calibrated.txt")
            if os.path.exists(calibrated_file):
                with open(calibrated_file, "r", encoding="utf-8") as f:
                    text_content = f.read().strip()
                source_file = "llm_calibrated.txt"
                logger.info(f"  使用校对文本作为源: {source_file}")

            # 降级到原始CapsWriter转录文本
            if not text_content:
                capswriter_file = os.path.join(cache_dir, "transcript_capswriter.txt")
                if os.path.exists(capswriter_file):
                    with open(capswriter_file, "r", encoding="utf-8") as f:
                        text_content = f.read().strip()
                    source_file = "transcript_capswriter.txt"
                    logger.info(f"  使用CapsWriter原始转录: {source_file}")

            # 最后降级到fallback_text
            if not text_content:
                text_content = fallback_text
                source_file = "fallback_text"
                logger.info(f"  使用降级文本: {source_file}")

            if not text_content:
                raise ValueError("无可用文本内容")

            logger.info(f"  文本长度: {len(text_content)} 字符")

            # 强制使用长文本渲染，不检测对话格式
            html_result = self._render_normal_text(text_content)

            logger.info(
                f"  CapsWriter长文本渲染完成，HTML长度: {len(html_result)} 字符"
            )
            return html_result

        except Exception as e:
            logger.error(f"CapsWriter长文本渲染失败 {cache_dir}: {e}", exc_info=True)
            raise

    def render_with_cache_analysis(
        self,
        cache_dir: str,
        fallback_text: Optional[str] = None,
        plain_structured_enabled: bool = False,
        chapters: Optional[List[Dict]] = None,
    ) -> str:
        """
        基于缓存分析的智能渲染
        简化版本：直接检查文件，不再使用 CacheCapabilities

        Args:
            cache_dir: 缓存目录路径
            fallback_text: 降级文本内容
            plain_structured_enabled: llm.structured_calibration_for_plain 开关值，
                透传给渲染策略判定（默认 False = 保守忽略 plain_structured 产物）
            chapters: 可选章节视图数据，仅 structured 路径用来插入内嵌章节头

        Returns:
            str: 渲染后的HTML
        """
        try:
            logger.info(f"开始智能渲染，缓存目录: {cache_dir}")

            # 直接选择渲染策略
            strategy = self._get_optimal_rendering_strategy(
                cache_dir, plain_structured_enabled
            )
            logger.info(f"  选择策略: {strategy}")

            if strategy == "structured":
                return self._render_from_structured_data(cache_dir, chapters=chapters)
            elif strategy == "capswriter_long_text":
                return self._render_capswriter_long_text(cache_dir, fallback_text)
            else:  # normal
                if fallback_text:
                    return self._render_normal_text(fallback_text)
                else:
                    logger.warning("无缓存且无fallback文本，返回空内容")
                    return (
                        f'<p style="color: #666; font-style: italic;">{t("render.empty")}</p>'
                    )

        except Exception as e:
            logger.error(f"智能渲染失败 {cache_dir}: {e}", exc_info=True)
            # 降级到基础文本渲染
            if fallback_text:
                return self._render_normal_text(fallback_text)
            else:
                return f'<p style="color: #666;">{t("render.failed")}</p>'

    def render_calibrated_content_smart(
        self,
        cache_dir: str,
        plain_structured_enabled: bool = False,
        chapters: Optional[List[Dict]] = None,
        *,
        transcript_source: Optional[str] = None,
        transcript_text: Optional[str] = None,
        structured_data: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        """Render the selected body: structured, calibrated, or original text.

        When ``transcript_source`` is supplied by ``ViewTokenResolver``, render
        that exact source deterministically without re-running directory
        strategy or file priority selection.

        Args:
            cache_dir: 缓存目录路径
            plain_structured_enabled: llm.structured_calibration_for_plain 开关值，
                仅在未传入 transcript_source 的兼容调用路径中透传给目录策略
            chapters: 可选章节视图数据，仅 structured 路径用来插入内嵌章节头
            transcript_source: resolver 选定的来源类型（structured/calibrated/original）
            transcript_text: resolver 选定的正文文本
            structured_data: resolver 选定的结构化对话对象

        Returns:
            str: 渲染后的HTML，无可用内容时返回None
        """
        if transcript_source is not None:
            if transcript_source == "structured":
                if structured_data is not None:
                    return self._render_from_structured_data(
                        cache_dir,
                        chapters=chapters,
                        structured_data=structured_data,
                    )
                if cache_dir and os.path.exists(cache_dir):
                    return self._render_from_structured_data(
                        cache_dir, chapters=chapters
                    )
                return None
            if isinstance(transcript_text, str) and transcript_text.strip():
                return self._render_normal_text(transcript_text)
            return None

        if not cache_dir or not os.path.exists(cache_dir):
            logger.debug(f"正文渲染：缓存目录不存在: {cache_dir}")
            return None

        try:
            calibrated_text: Optional[str] = None
            calibrated_file = os.path.join(cache_dir, "llm_calibrated.txt")
            if os.path.exists(calibrated_file):
                with open(calibrated_file, "r", encoding="utf-8") as f:
                    calibrated_text = f.read()

            logger.info(f"开始正文渲染: {cache_dir}")
            return self.render_with_cache_analysis(
                cache_dir,
                fallback_text=calibrated_text,
                plain_structured_enabled=plain_structured_enabled,
                chapters=chapters,
            )

        except Exception as e:
            logger.error(f"智能渲染校对文本失败 {cache_dir}: {e}", exc_info=True)
            return None


def _format_chapter_seconds(seconds: Optional[float]) -> str:
    """Format chapter start/end seconds as mm:ss (or h:mm:ss). Empty if unknown."""
    if seconds is None:
        return ""
    try:
        total = float(seconds)
    except (TypeError, ValueError):
        return ""
    if total != total or total < 0:  # NaN / negative
        return ""
    total_i = int(total)
    hours, remainder = divmod(total_i, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _map_chapter_to_dialog_index(
    chapter: Dict[str, Any],
    raw_seg: Optional[int],
    dialog_bounds: List[tuple[Optional[float], Optional[float]]],
) -> Optional[int]:
    """Map an out-of-range chapter anchor (e.g. raw segment index on merged dialogs)
    to the corresponding rendered dialog index by timestamp or clamping."""
    if not dialog_bounds:
        return None
    ch_start = parse_time_to_seconds(chapter.get("start_time"))
    if ch_start is not None:
        for idx, (d_start, _) in enumerate(dialog_bounds):
            if d_start == ch_start:
                return idx
        for idx, (d_start, d_end) in enumerate(dialog_bounds):
            if d_start is not None and d_end is not None and d_start <= ch_start < d_end:
                return idx
        for idx, (d_start, d_end) in enumerate(dialog_bounds):
            if d_start is not None and d_end is not None and d_start <= ch_start <= d_end:
                return idx
        for idx, (d_start, _) in enumerate(dialog_bounds):
            if d_start is not None and d_start >= ch_start:
                return idx
        return len(dialog_bounds) - 1
    if raw_seg is not None:
        return min(max(raw_seg, 0), len(dialog_bounds) - 1)
    return None


def _render_chapter_anchor(chapter: Optional[Dict]) -> str:
    """Render an inline chapter header for the structured transcript body.

    T11 DOM contract::

        <div class="chapter-anchor" id="chapter-anchor-{index}"
             data-chapter-index="{index}">
          <span class="chapter-anchor-time">{mm:ss}</span>
          <span class="chapter-anchor-title">{title}</span>
          <p class="chapter-anchor-gist">{gist}</p>   <!-- only when gist -->
        </div>

    Security: ``title`` and ``gist`` are always passed through
    ``html.escape`` (LLM output). The gist paragraph is omitted entirely
    when the gist is empty.
    Callers must only pass chapters whose ``jump_ok`` is True.
    """
    if not chapter:
        return ""
    try:
        index = int(chapter.get("index"))
    except (TypeError, ValueError):
        index = 0
    raw_title = chapter.get("title")
    safe_title = html.escape("" if raw_title is None else str(raw_title))
    safe_time = html.escape(_format_chapter_seconds(chapter.get("start_time")))
    raw_gist = chapter.get("gist")
    safe_gist = html.escape("" if raw_gist is None else str(raw_gist))
    gist_html = (
        f'<p class="chapter-anchor-gist">{safe_gist}</p>' if safe_gist else ""
    )
    return (
        f'<div class="chapter-anchor" id="chapter-anchor-{index}" '
        f'data-chapter-index="{index}">'
        f'<span class="chapter-anchor-time">{safe_time}</span>'
        f'<span class="chapter-anchor-title">{safe_title}</span>'
        f"{gist_html}"
        f"</div>"
    )


def render_transcript_content(text: str) -> str:
    """
    渲染转录内容的便捷函数（基于文本检测）

    Args:
        text: 转录文本

    Returns:
        str: 渲染后的HTML
    """
    renderer = DialogRenderer()
    return renderer.render_dialog_html(text)


def render_calibrated_content_smart(
    cache_dir: str,
    plain_structured_enabled: bool = False,
    chapters: Optional[List[Dict]] = None,
    *,
    transcript_source: Optional[str] = None,
    transcript_text: Optional[str] = None,
    structured_data: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """
    智能渲染校对文本内容的便捷函数

    Args:
        cache_dir: 缓存目录路径
        plain_structured_enabled: llm.structured_calibration_for_plain 开关值，
            仅在未传入 transcript_source 的兼容调用路径中透传给目录策略
        chapters: 可选章节视图数据，仅 structured 路径用来插入内嵌章节头
        transcript_source: resolver 选定的来源类型（structured/calibrated/original）
        transcript_text: resolver 选定的正文文本
        structured_data: resolver 选定的结构化对话对象

    Returns:
        str: 渲染后的HTML，无可用内容时返回None
    """
    renderer = DialogRenderer()
    return renderer.render_calibrated_content_smart(
        cache_dir,
        plain_structured_enabled=plain_structured_enabled,
        chapters=chapters,
        transcript_source=transcript_source,
        transcript_text=transcript_text,
        structured_data=structured_data,
    )


def render_transcript_content_smart(
    cache_dir: str, fallback_text: Optional[str] = None
) -> str:
    """
    智能渲染转录内容的便捷函数（基于缓存分析）

    Args:
        cache_dir: 缓存目录路径
        fallback_text: 降级文本内容

    Returns:
        str: 渲染后的HTML
    """
    renderer = DialogRenderer()
    return renderer.render_with_cache_analysis(cache_dir, fallback_text)
