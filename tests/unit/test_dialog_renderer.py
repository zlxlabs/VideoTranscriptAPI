import sys
import os

# 添加项目根目录到路径

from src.video_transcript_api.utils.rendering import DialogRenderer, render_transcript_content

def test_dialog_detection():
    """测试对话检测功能"""
    renderer = DialogRenderer()
    
    # 测试多人对话文本
    dialog_text = """知白：嗯，欢迎来到知行小酒馆，这是一档有知有行出品的播客节目。
少楠：承认自己是弱者，不是自我否定，反而能让人活得更有生命力。
知白：这是中年危机的一种褒义的说法。"""
    
    assert renderer.detect_dialog_mode(dialog_text) == True
    
    # 测试普通文本
    normal_text = """这是一段普通的文本内容，没有说话人标识。
它包含多个段落，但不是对话格式。
这种文本应该被识别为普通模式。"""
    
    assert renderer.detect_dialog_mode(normal_text) == False

def test_dialog_parsing():
    """测试对话解析功能"""
    renderer = DialogRenderer()
    
    dialog_text = """知白：欢迎来到小酒馆。
少楠：很高兴来到这里。
知白：今天我们聊什么？"""
    
    dialogs = renderer.parse_dialog_content(dialog_text)
    
    assert len(dialogs) == 3
    assert dialogs[0]['speaker'] == '知白'
    assert dialogs[0]['content'] == '欢迎来到小酒馆。'
    assert dialogs[1]['speaker'] == '少楠'
    assert dialogs[1]['content'] == '很高兴来到这里。'

def test_html_rendering():
    """测试HTML渲染功能"""
    # 测试对话渲染
    dialog_text = """知白：欢迎大家。
少楠：谢谢邀请。"""
    
    html = render_transcript_content(dialog_text)
    
    assert 'dialog-container' in html
    assert 'speaker-tag' in html
    assert '知白' in html
    assert '少楠' in html
    
    # 测试普通文本渲染
    normal_text = """这是普通文本。
包含多个段落。"""
    
    html = render_transcript_content(normal_text)
    
    assert '<p>' in html
    assert 'dialog-container' not in html

def test_speaker_colors():
    """测试说话人颜色分配"""
    renderer = DialogRenderer()
    
    speakers = ['知白', '少楠', '主持人']
    
    color1 = renderer.get_speaker_color('知白', speakers)
    color2 = renderer.get_speaker_color('少楠', speakers)
    
    assert color1 != color2  # 不同说话人应该有不同颜色
    assert color1.startswith('#')  # 应该是十六进制颜色

def test_smart_paragraph_split():
    """测试智能分段功能"""
    renderer = DialogRenderer()
    
    # 测试1: 短文本不分段（小于100字符）
    short_text = "这是一段短文本。"
    result = renderer.smart_paragraph_split(short_text)
    assert result == short_text
    
    # 测试2: 足够长的文本才会分段（至少100字符）
    long_text = "这是第一句话。" * 15  # 创建足够长的文本
    assert len(long_text) >= 100  # 确保超过100字符阈值
    result = renderer.smart_paragraph_split(long_text)
    # 长文本应该触发智能分段逻辑
    assert isinstance(result, str)
    
    # 测试3: 中英文标点符号混合（足够长）
    mixed_text = "Hello world! 这是中文内容。How are you? 你好吗？I am fine. 我很好。Thank you! 谢谢你！" * 3
    assert len(mixed_text) >= 100  # 确保足够长
    result = renderer.smart_paragraph_split(mixed_text)
    assert isinstance(result, str)
    
    # 测试4: 逗号强制断句（超长句子）
    comma_text = "这是一个非常长的句子，" * 10 + "包含很多逗号分隔的内容。"
    assert len(comma_text) >= 100  # 确保足够长
    result = renderer.smart_paragraph_split(comma_text)
    assert isinstance(result, str)  # 基本验证返回字符串

def test_dialog_rendering_styles():
    """测试对话渲染的样式和视觉效果"""
    renderer = DialogRenderer()
    
    dialog_text = """知白：欢迎来到知行小酒馆，这是一档有知有行出品的播客节目。我们关注投资，更关注怎样更好地生活。我是知白。

少楠：承认自己是弱者，不是自我否定，反而能让人活得更有生命力。因为你不需要背着全能的包袱，可以更坦然地面对自己能做什么、不能做什么。这种坦然会让你更加专注于自己真正能做的事情，从而获得更好的结果。

知白：这是中年危机的一种褒义的说法。当我们开始承认自己的局限性时，反而能够找到真正适合自己的道路。"""
    
    html = renderer.render_dialog_html(dialog_text)
    
    # 检查基本结构
    assert 'dialog-container' in html
    assert 'dialog-item' in html
    assert 'speaker-tag' in html
    assert 'dialog-content' in html
    
    # 检查说话人标签
    assert '知白' in html
    assert '少楠' in html
    
    # 检查颜色样式（主角优先配色通过 CSS 变量下发）
    assert '--speaker-color:' in html
    assert '#' in html  # 十六进制颜色
    assert 'data-speaker-key=' in html
    
    # 检查内容分段效果
    assert '<p>' in html or '<br>' in html  # 应该有段落或换行
    
    print("对话渲染HTML结构测试通过")

def test_speaker_tag_centering():
    """测试说话人标签的居中对齐效果"""
    renderer = DialogRenderer()
    
    # 使用多人对话测试，确保被识别为对话格式
    dialog_text = """知白：欢迎大家。
少楠：谢谢邀请。"""
    
    html = renderer.render_dialog_html(dialog_text)
    
    # 说话人标签应该包含在speaker-tag类中
    assert 'speaker-tag' in html
    assert '知白' in html
    assert '少楠' in html
    
    # 检查HTML结构的完整性
    assert html.count('<div class="dialog-item" data-speaker-key=') == 2  # 两个说话人
    assert html.count('<div class="speaker-tag"') == 2
    assert html.count('<div class="dialog-content">') == 2
    
    print("说话人标签结构测试通过")

def test_long_text_paragraph_handling():
    """测试长文本的智能分段处理"""
    renderer = DialogRenderer()
    
    # 创建多人对话，确保被识别为对话格式
    long_content = "这是一个很长很长的内容，" * 20 + "应该会被智能分段处理。这里有更多的句子。还有更多的内容要处理。"
    dialog_text = f"""知白：{long_content}
少楠：这是另一个说话人的回应。"""
    
    html = renderer.render_dialog_html(dialog_text)
    
    # 检查是否应用了智能分段
    assert 'dialog-container' in html
    
    # 长文本应该包含段落分隔
    dialog_content_sections = html.split('<div class="dialog-content">')
    if len(dialog_content_sections) > 1:
        # 获取第一个对话内容区域
        first_content = dialog_content_sections[1].split('</div>')[0]
        
        # 检查是否有段落标签或换行
        has_paragraphs = '<p>' in first_content
        has_breaks = '<br>' in first_content
        
        assert has_paragraphs or has_breaks, "长文本应该包含段落分隔或换行"
    
    print("长文本分段处理测试通过")

if __name__ == "__main__":
    print("开始测试对话渲染器...")
    
    try:
        test_dialog_detection()
        print("√ 对话检测测试通过")
        
        test_dialog_parsing() 
        print("√ 对话解析测试通过")
        
        test_html_rendering()
        print("√ HTML渲染测试通过")
        
        test_speaker_colors()
        print("√ 说话人颜色测试通过")
        
        # 新增的测试
        test_smart_paragraph_split()
        print("√ 智能分段功能测试通过")
        
        test_dialog_rendering_styles()
        print("√ 对话渲染样式测试通过")
        
        test_speaker_tag_centering()
        print("√ 说话人标签结构测试通过")
        
        test_long_text_paragraph_handling()
        print("√ 长文本分段处理测试通过")
        
        print("\n所有测试通过！")
        
    except Exception as e:
        print(f"测试失败: {e}")
        import traceback
        traceback.print_exc()
    
    # 演示实际输出
    print("\n=== 演示输出 ===")
    
    sample_dialog = """知白：欢迎来到知行小酒馆，这是一档有知有行出品的播客节目，我们关注投资，更关注怎样更好地生活。我是知白。

少楠：承认自己是弱者，不是自我否定，反而能让人活得更有生命力。因为你不需要背着全能的包袱，可以更坦然地面对自己能做什么、不能做什么。这种坦然会让你更加专注于自己真正能做的事情，从而获得更好的结果。

知白：这是中年危机的一种褒义的说法。当我们开始承认自己的局限性时，反而能够找到真正适合自己的道路。"""
    
    # 测试智能分段功能
    print("\n1. 智能分段功能演示:")
    renderer = DialogRenderer()
    long_text = "这是第一句话。这是第二句话，包含很多内容。这是第三句话。这是第四句话。这是第五句话。这是第六句话。这是第七句话。这是第八句话。"
    segmented = renderer.smart_paragraph_split(long_text)
    print("原文:", long_text[:50] + "...")
    print("分段后:", segmented.replace('\n\n', ' [段落分隔] '))
    
    # 测试对话渲染
    print("\n2. 对话渲染演示:")
    html_output = render_transcript_content(sample_dialog)
    print("HTML结构包含:")
    if 'dialog-container' in html_output:
        print("- dialog-container (对话容器)")
    if 'speaker-tag' in html_output:
        print("- speaker-tag (说话人标签)")
    if 'dialog-content' in html_output:
        print("- dialog-content (对话内容)")
    if '--speaker-color:' in html_output:
        print("- 颜色样式 (说话人区分)")
    
    print(f"生成HTML长度: {len(html_output)} 字符")
    
    # 测试普通文本
    print("\n3. 普通文本渲染:")
    normal_text = """这是一段普通的转录文本，没有明确的说话人标识。

它可能来自单人演讲或者没有启用说话人识别功能的转录。

这种文本将使用普通段落样式进行渲染。"""
    
    normal_html = render_transcript_content(normal_text)
    print("普通文本HTML特征:")
    if '<p>' in normal_html:
        print("- 包含段落标签")
    if 'dialog-container' not in normal_html:
        print("- 不包含对话容器（正确）")
    
    print(f"生成HTML长度: {len(normal_html)} 字符")


def test_estimated_timestamp_omits_data_start_time_and_marks_estimated(tmp_path):
    """#446: dialogs with time_estimated=True must not emit an exact jumpable
    data-start-time attribute and must visibly mark the rendered time tag."""
    import json

    processed = {
        "dialogs": [
            {
                "speaker": "Alice",
                "speaker_id": "S1",
                "segment_id": "seg_00080000_s1",
                "start_time": "00:01:20",
                "end_time": "00:01:21",
                "text": "Exact timestamp segment.",
            },
            {
                "speaker": "Alice",
                "speaker_id": "S1",
                "segment_id": "seg_00040000_s1",
                "start_time": "00:00:40",
                "end_time": "00:01:20",
                "time_estimated": True,
                "text": "Interpolated timestamp segment.",
            },
            {
                "speaker": "Alice",
                "speaker_id": "S1",
                "segment_id": "seg_00000000_s1",
                "start_time": None,
                "end_time": None,
                "time_estimated": True,
                "text": "Timeless estimated segment.",
            },
        ]
    }
    (tmp_path / "llm_processed.json").write_text(
        json.dumps(processed, ensure_ascii=False), encoding="utf-8"
    )

    html_out = DialogRenderer()._render_from_structured_data(str(tmp_path))

    dlg0_block = html_out.split('id="dlg-0"')[1].split('id="dlg-1"')[0]
    dlg1_block = html_out.split('id="dlg-1"')[1].split('id="dlg-2"')[0]
    dlg2_block = html_out.split('id="dlg-2"')[1]

    assert 'data-start-time="00:01:20"' in dlg0_block
    assert '<span class="time-tag">00:01:20</span>' in dlg0_block
    assert "data-time-estimated" not in dlg0_block

    assert "data-start-time" not in dlg1_block
    assert 'data-time-estimated="true"' in dlg1_block
    assert "~00:00:40" in dlg1_block

    assert "data-start-time" not in dlg2_block
    assert "time-tag" not in dlg2_block
    assert 'data-time-estimated="true"' in dlg2_block


def test_raw_segment_chapter_indices_render_all_chapters_when_dialogs_merged(tmp_path):
    """#456: when source.kind='segments' chapters outnumber merged dialogs,
    chapters with start_seg >= len(dialogs) must map by start_time instead of being dropped."""
    import json

    processed = {
        "dialogs": [
            {
                "speaker": "Alice",
                "speaker_id": "S1",
                "segment_id": "seg_00000000_s1",
                "start_time": "00:00:00",
                "end_time": "00:01:30",
                "text": "Merged part one and two.",
            },
            {
                "speaker": "Alice",
                "speaker_id": "S1",
                "segment_id": "seg_00090000_s1",
                "start_time": "00:01:30",
                "end_time": "00:03:00",
                "text": "Merged part three and four.",
            },
        ]
    }
    (tmp_path / "llm_processed.json").write_text(
        json.dumps(processed, ensure_ascii=False), encoding="utf-8"
    )
    chapters = [
        {"index": 0, "title": "Opening", "gist": "First", "start_time": 0.0, "start_seg": 0, "jump_ok": True},
        {"index": 1, "title": "Deep Dive", "gist": "Middle", "start_time": 45.0, "start_seg": 2, "jump_ok": True},
        {"index": 2, "title": "Conclusion", "gist": "Final", "start_time": 120.0, "start_seg": 4, "jump_ok": True},
    ]

    html_out = DialogRenderer()._render_from_structured_data(str(tmp_path), chapters=chapters)

    a0 = html_out.find('id="chapter-anchor-0"')
    a1 = html_out.find('id="chapter-anchor-1"')
    dlg0 = html_out.find('id="dlg-0"')
    a2 = html_out.find('id="chapter-anchor-2"')
    dlg1 = html_out.find('id="dlg-1"')
    assert -1 < a0 < a1 < dlg0 < a2 < dlg1


def test_chapter_timestamps_override_in_range_raw_index_and_shared_boundary(tmp_path):
    import json

    dialogs = [
        {"speaker": "A", "text": "first", "start_time": 0, "end_time": 10},
        {"speaker": "A", "text": "second", "start_time": 10, "end_time": 20},
    ]
    (tmp_path / "llm_processed.json").write_text(json.dumps({"dialogs": dialogs}))
    chapters = [
        {"index": 0, "title": "Inside first", "start_seg": 1, "start_time": 5, "jump_ok": True},
        {"index": 1, "title": "At boundary", "start_seg": 0, "start_time": 10, "jump_ok": True},
    ]
    html = DialogRenderer()._render_from_structured_data(str(tmp_path), chapters=chapters)
    assert -1 < html.find('id="chapter-anchor-0"') < html.find('id="dlg-0"')
    assert html.find('id="dlg-0"') < html.find('id="chapter-anchor-1"') < html.find('id="dlg-1"')


def test_smart_paragraph_split_preserves_decimal_numbers():
    """#573: decimal points between digits must not trigger sentence breaks."""
    renderer = DialogRenderer()
    text = (
        "这里是一段超过一百个字的中文测试文本用于验证小数点不会被误判为英文句号"
        "从而导致段落被错误拆开，具体数值是0.9以及圆周率3.14还有版本号v2.0"
        "以及全角数字1.\uff11，这些数字的交通行为学意义使行人的脆弱性非常清晰。"
    )
    out = renderer.smart_paragraph_split(text)
    for token in ("0.9", "3.14", "v2.0", "1.\uff11"):
        assert token in out

    html_out = renderer._render_from_structured_data(
        "",
        structured_data={
            "dialogs": [
                {
                    "speaker": "Host",
                    "start_time": "00:00:00",
                    "text": text,
                }
            ]
        },
    )
    for token in ("0.9", "3.14", "v2.0", "1.\uff11"):
        assert token in html_out


def test_smart_paragraph_split_preserves_literal_html_entity_semicolon():
    """#573: pause-mark splitting must not cut at the semicolon closing a literal HTML entity."""
    renderer = DialogRenderer()
    prefix = "This is a deliberately long English sentence to push the cursor past eighty characters "
    text = (
        prefix
        + "with &quot;quoted&quot; and It&#x27;s continuing without splitting inside the entity "
        "until the very end of this sentence."
    )
    out = renderer.smart_paragraph_split(text)
    assert "&quot;quoted&quot;" in out
    assert "It&#x27;s" in out


def test_render_dialog_html_escapes_after_split_without_splitting_entities():
    """#573: render_dialog_html must split raw text first and escape afterwards."""
    renderer = DialogRenderer()
    prefix = "This is a deliberately long English sentence to push the cursor past eighty characters "
    long_line = (
        prefix
        + "It's O'Reilly \"quoted\" &quot; and <script>alert(1)</script> "
        "continuing smoothly until the very end of this very long sentence."
    )
    dialog_text = f"Alice: {long_line}\nBob: Short reply."
    html_out = renderer.render_dialog_html(dialog_text)
    assert "It&#x27;s" in html_out
    assert "O&#x27;Reilly" in html_out
    assert "&quot;quoted&quot;" in html_out
    assert "&amp;quot;" in html_out
    assert "<script>" not in html_out
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_out


def test_structured_render_escapes_after_split_without_splitting_entities():
    """#573: _render_from_structured_data must split raw text first and escape afterwards."""
    renderer = DialogRenderer()
    prefix = "This is a deliberately long English sentence to push the cursor past eighty characters "
    long_line = (
        prefix
        + "It's O'Reilly \"quoted\" &quot; and <script>alert(1)</script> "
        "continuing smoothly until the very end of this very long sentence."
    )
    html_out = renderer._render_from_structured_data(
        "",
        structured_data={
            "dialogs": [
                {
                    "speaker": "Alice",
                    "start_time": "00:00:00",
                    "text": long_line,
                }
            ]
        },
    )
    assert "It&#x27;s" in html_out
    assert "O&#x27;Reilly" in html_out
    assert "&quot;quoted&quot;" in html_out
    assert "&amp;quot;" in html_out
    assert "<script>" not in html_out
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_out


def test_smart_paragraph_split_chinese_sentences_no_extra_ascii_space():
    """#573: CJK sentences joined into a paragraph must not get extra ASCII spaces."""
    renderer = DialogRenderer()
    text = (
        "第一句话在这里完整地表达了一个核心观点。"
        "第二句话进一步补充了这个观点的背景和前提条件。"
        "第三句话给出具体的例子来说明这个现象在现实中如何发生。"
        "第四句话总结前面的内容并引出下一段的讨论。"
    )
    out = renderer.smart_paragraph_split(text)
    assert "。 " not in out


def test_plain_structured_skips_smart_paragraph_split_and_preserves_newlines():
    """#573: mode=='plain_structured' must bypass smart_paragraph_split and keep line breaks."""
    renderer = DialogRenderer()
    first_para = (
        "这里是一段超过一百个字的中文测试文本用于验证无说话人结构化段落不会被二次拆段。"
        "第二句话包含数值0.9并且继续展开说明交通行为学意义。"
        "第三句话故意写得更长一些以确保如果走二次拆段就一定会触发分段逻辑。"
    )
    text = f"{first_para}\n单换行保留。<script>alert(1)</script>\n\n第二段内容在这里。"
    html_out = renderer._render_from_structured_data(
        "",
        structured_data={
            "mode": "plain_structured",
            "dialogs": [
                {
                    "start_time": "00:00:00",
                    "text": text,
                }
            ],
        },
    )
    assert html_out.count('class="paragraph-break"') == 1
    assert "单换行保留。" in html_out
    assert "<br>单换行保留。" in html_out
    assert "0.9" in html_out
    assert "<script>" not in html_out
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_out


def test_smart_paragraph_split_preserves_domains_and_ellipsis():
    """#573: ASCII dotted tokens (domains/filenames) and internal ellipsis dots must not split."""
    renderer = DialogRenderer()
    text = (
        "这里是一段超过一百个字的中文测试文本用于验证域名和省略号不会被拆开，"
        "访问 example.com 或 sum.zlxlabs.com 查看详情... 后面继续补充足够长度的说明内容"
        "以确保智能分段逻辑完整触发并且不会把域名或省略号内部劈开。"
    )
    out = renderer.smart_paragraph_split(text)
    for token in ("example.com", "sum.zlxlabs.com", "..."):
        assert token in out

    html_out = renderer._render_from_structured_data(
        "",
        structured_data={
            "dialogs": [
                {
                    "speaker": "Host",
                    "start_time": "00:00:00",
                    "text": text,
                }
            ]
        },
    )
    for token in ("example.com", "sum.zlxlabs.com", "..."):
        assert token in html_out


def test_smart_paragraph_split_preserves_source_space_before_cjk_and_no_extra_cjk_space():
    """#573: existing space between sentences (e.g. 'Hello. 你好。') must stay; CJK-to-CJK stays tight."""
    renderer = DialogRenderer()
    text = (
        "Hello. 你好。"
        "第一句。第二句。"
        "这里继续补充一段足够长的中文内容以确保文本总长度超过一百个字符从而触发智能分段逻辑，"
        "同时验证中英混排的原有空格被完整保留而纯中文句号后没有多余空格。"
    )
    out = renderer.smart_paragraph_split(text)
    assert "Hello. 你好。" in out
    assert "第一句。第二句。" in out
    assert "。 " not in out


def test_smart_paragraph_split_preserves_idn_urls_and_splits_trailing_period():
    """#573: URL spans (including IDNs) stay intact while a trailing '.' still ends the sentence."""
    renderer = DialogRenderer()
    text = (
        "这里是一段超过一百个字的中文测试文本用于验证国际化域名不会被拆开："
        "请看 https://example.中国/path 和 https://测试.中国 以及 www.example.中国，"
        "还有裸域名 测试.com 和 example.com 与数值 0.9 以及省略号... "
        "Here is extra context before Visit https://example.com. Next sentence."
    )
    out = renderer.smart_paragraph_split(text)
    for token in (
        "https://example.中国/path",
        "https://测试.中国",
        "www.example.中国",
        "测试.com",
        "example.com",
        "0.9",
        "...",
    ):
        assert token in out
    assert "Visit https://example.com." in out
    trailing = (
        "This opening sentence provides enough length to trigger the paragraph break check right on time. "
        "Visit https://example.com. Next sentence continues below."
    )
    trailing_out = renderer.smart_paragraph_split(trailing)
    assert "https://example.com.\n\nNext sentence continues below." in trailing_out


def test_smart_paragraph_split_keeps_unspaced_english_sentence_boundaries():
    """#573: dot protection must not suppress unspaced sentence boundaries like 'one.Sentence'."""
    renderer = DialogRenderer()
    text = (
        "Sentence one with enough words to exceed the split threshold."
        "Sentence two continues right after the period without whitespace."
        "Sentence three adds more prose for paragraph grouping."
        "Sentence four completes the first paragraph boundary."
        "Sentence five starts a brand new paragraph."
    )
    out = renderer.smart_paragraph_split(text)
    assert "threshold. Sentence two" in out
    assert "whitespace.\n\nSentence three" in out
