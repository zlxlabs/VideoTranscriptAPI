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


def test_plain_structured_skips_smart_paragraph_split(tmp_path):
    """plain_structured artifacts must bypass smart_paragraph_split so decimals
    like 0.9, contractions like It's, and upstream paragraph boundaries stay intact."""
    import json

    long_paragraph = (
        "Model accuracy reached 0.9 in the latest evaluation. "
        "It's much cleaner than before. "
        "This is a Chinese sentence to keep the block well over the split threshold." * 2
    )
    assert len(long_paragraph) > 160
    processed = {
        "mode": "plain_structured",
        "dialogs": [
            {
                "start_time": "00:00:00",
                "end_time": "00:00:30",
                "text": long_paragraph,
            }
        ],
    }
    (tmp_path / "llm_processed.json").write_text(
        json.dumps(processed, ensure_ascii=False), encoding="utf-8"
    )

    html_out = DialogRenderer()._render_from_structured_data(str(tmp_path))

    assert "paragraph-break" not in html_out
    assert "0.9" in html_out
    assert "It&#x27;s" in html_out


def test_render_dialog_html_escapes_after_smart_split_without_splitting_entities():
    """render_dialog_html must split raw text before html.escape so escaped
    quotes/entities past char 80 are never split on ';' and <script> stays escaped."""
    renderer = DialogRenderer()
    payload = (
        "a" * 82
        + "It's &quot;hello&quot; <script>alert(1)</script> end of line."
    )
    dialog_text = f"Alice: {payload}\nBob: ok"

    html_out = renderer.render_dialog_html(dialog_text)

    assert "It&#x27;s" in html_out
    assert "&amp;quot;hello&amp;quot;" in html_out
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_out
    assert "<script>" not in html_out


def test_structured_non_plain_escapes_after_smart_split_without_splitting_entities(tmp_path):
    """Non-plain structured rendering must also split raw text before html.escape."""
    import json

    payload = (
        "a" * 82
        + "It's &quot;hello&quot; <script>alert(1)</script> end of line."
    )
    processed = {
        "dialogs": [
            {
                "speaker": "Alice",
                "start_time": "00:00:00",
                "end_time": "00:00:10",
                "text": payload,
            }
        ]
    }
    (tmp_path / "llm_processed.json").write_text(
        json.dumps(processed, ensure_ascii=False), encoding="utf-8"
    )

    html_out = DialogRenderer()._render_from_structured_data(str(tmp_path))

    assert "It&#x27;s" in html_out
    assert "&amp;quot;hello&amp;quot;" in html_out
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_out
    assert "<script>" not in html_out


def test_smart_paragraph_split_cjk_join_and_preserves_original_space():
    """smart_paragraph_split must not insert ASCII spaces between Chinese
    sentences, while preserving an existing space in 'Hello. \u4f60\u597d\u3002'."""
    renderer = DialogRenderer()

    cjk_text = (
        "\u7b2c\u4e00\u53e5\u8bdd\u5185\u5bb9\u8db3\u591f\u957f\u7528\u4e8e\u6d4b\u8bd5\u3002"
        "\u7b2c\u4e8c\u53e5\u8bdd\u5185\u5bb9\u540c\u6837\u8db3\u591f\u957f\u3002"
    ) * 4
    assert len(cjk_text) >= 100
    cjk_result = renderer.smart_paragraph_split(cjk_text)
    assert "\u3002 " not in cjk_result
    assert "\u3002\n\n" in cjk_result

    mixed_text = (
        "Hello. \u4f60\u597d\u3002"
        + "\u8fd9\u662f\u4e00\u6bb5\u7528\u4e8e\u8d85\u8fc7\u4e00\u767e\u5b57\u7b26\u9608\u503c\u7684\u8865\u5145\u4e2d\u6587\u53e5\u5b50\u3002" * 5
    )
    assert len(mixed_text) >= 100
    mixed_result = renderer.smart_paragraph_split(mixed_text)
    assert "Hello. \u4f60\u597d\u3002" in mixed_result
    assert "\u3002 " not in mixed_result


def test_smart_paragraph_split_and_non_plain_structured_preserve_inline_dots(tmp_path):
    """ASCII '.' followed by non-space non-closer must not split decimals, versions,
    domains, URLs, or ellipses in either smart_paragraph_split or structured rendering."""
    import json

    tokens = [
        "0.9",
        "3.14",
        "v2.0",
        "example.com",
        "EXAMPLE.COM",
        "README.MD",
        "example.\u4e2d\u56fd",
        "https://example.\u4e2d\u56fd/path",
        "wait...",
    ]
    text = (
        "Check values 0.9 and 3.14 and v2.0 right now. "
        "Visit example.com or EXAMPLE.COM and read README.MD today. "
        "Also check example.\u4e2d\u56fd and https://example.\u4e2d\u56fd/path please. "
        "Hold on wait... Final sentence completes the block."
    )
    assert len(text) >= 100

    renderer = DialogRenderer()
    split_out = renderer.smart_paragraph_split(text)
    assert "\n\n" in split_out
    for token in tokens:
        assert token in split_out, f"token broken by smart_paragraph_split: {token}"

    processed = {
        "dialogs": [
            {
                "speaker": "Alice",
                "start_time": "00:00:00",
                "end_time": "00:00:20",
                "text": text,
            }
        ]
    }
    (tmp_path / "llm_processed.json").write_text(
        json.dumps(processed, ensure_ascii=False), encoding="utf-8"
    )
    html_out = renderer._render_from_structured_data(str(tmp_path))
    assert "paragraph-break" in html_out
    for token in tokens:
        assert token in html_out, f"token broken by structured render: {token}"


def test_smart_paragraph_split_handles_raw_quotes_without_suppressing_breaks():
    """Raw English and Chinese closing quotes/brackets after sentence-end marks must
    stay attached to their sentence and must not suppress paragraph splitting."""
    renderer = DialogRenderer()

    english_quoted = (
        'He said "done." Next sentence continues smoothly. '
        '"Another quote." Fourth sentence ends cleanly. '
        'Fifth sentence wraps up the first block. Sixth sentence finishes.'
    )
    assert len(english_quoted) >= 100
    eng_out = renderer.smart_paragraph_split(english_quoted)
    assert "\n\n" in eng_out
    assert 'He said "done."' in eng_out
    assert '"Another quote."' in eng_out
    eng_paragraphs = eng_out.split("\n\n")
    assert len(eng_paragraphs) >= 2
    assert eng_paragraphs[0].endswith('Fourth sentence ends cleanly.')

    chinese_quoted = (
        "\u4ed6\u8bf4\u201c\u5b8c\u6210\u4e86\u3002\u201d\u4e0b\u4e00\u53e5\u3002"
        "\u5979\u56de\u7b54\u201c\u597d\u7684\u3002\u201d\u7b2c\u56db\u53e5\u3002"
        + "\u7b2c\u4e94\u53e5\u7ee7\u7eed\u8bf4\u660e\u5185\u5bb9\u5e76\u8d85\u8fc7\u957f\u5ea6\u9608\u503c\u3002" * 5
    )
    assert len(chinese_quoted) >= 100
    zh_out = renderer.smart_paragraph_split(chinese_quoted)
    assert "\n\n" in zh_out
    assert "\u5b8c\u6210\u4e86\u3002\u201d\u4e0b\u4e00\u53e5\u3002" in zh_out
    assert "\u597d\u7684\u3002\u201d\u7b2c\u56db\u53e5\u3002" in zh_out
    zh_paragraphs = zh_out.split("\n\n")
    assert len(zh_paragraphs) >= 2
    assert zh_paragraphs[0].endswith("\u7b2c\u56db\u53e5\u3002")


def test_smart_paragraph_split_preserves_dot_closer_inside_url_paths():
    """URLs containing '.)' or \"'.\" followed by path characters must stay intact,
    while '(See example.com.) Next sentence.' must still split after the closer."""
    renderer = DialogRenderer()
    urls = [
        "https://example.com/foo.)bar",
        "https://en.wikipedia.org/wiki/Foo_(bar.)/baz",
        "https://example.com/a.'b",
    ]
    text = (
        "Check https://example.com/foo.)bar and "
        "https://en.wikipedia.org/wiki/Foo_(bar.)/baz and "
        "https://example.com/a.'b right now. "
        "(See example.com.) Next sentence continues here. "
        "Another sentence pushes length past the threshold cleanly."
    )
    assert len(text) >= 100

    out = renderer.smart_paragraph_split(text)
    assert "\n\n" in out
    for url in urls:
        assert url in out, f"url broken by smart_paragraph_split: {url}"
    assert "(See example.com.)" in out
    paragraphs = out.split("\n\n")
    assert paragraphs[0].endswith("(See example.com.)")


def test_smart_paragraph_split_does_not_insert_space_after_closing_quote():
    """When sentences joined into the same paragraph had no space after a closing
    ASCII quote in raw text, smart_paragraph_split must not synthesize one."""
    renderer = DialogRenderer()
    text = (
        '\u4ed6\u8bf4"\u5b8c\u6210\u4e86\u3002"Next. '
        'He said "OK!"next. '
        + "\u8fd9\u662f\u4e00\u6bb5\u8865\u5145\u5185\u5bb9\u7528\u4e8e\u8d85\u8fc7\u4e00\u767e\u5b57\u7b26\u9608\u503c\u3002" * 5
    )
    assert len(text) >= 100

    out = renderer.smart_paragraph_split(text)
    assert '\u4ed6\u8bf4"\u5b8c\u6210\u4e86\u3002"Next.' in out
    assert 'He said "OK!"next.' in out
    assert '"\u5b8c\u6210\u4e86\u3002" Next.' not in out
    assert '"OK!" next.' not in out
