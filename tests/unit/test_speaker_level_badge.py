import json
import re

from video_transcript_api.i18n import ui_language_scope
from video_transcript_api.utils.rendering.dialog_renderer import DialogRenderer


def _render_payload(tmp_path, serialized_payload, language="zh-CN"):
    cache_dir = tmp_path / "render"
    cache_dir.mkdir()
    (cache_dir / "llm_processed.json").write_text(serialized_payload, encoding="utf-8")
    with ui_language_scope(language):
        return DialogRenderer()._render_from_structured_data(str(cache_dir))


def _legacy_html():
    return "\n".join([
        '<div class="dialog-container">',
        "",
        '                <div id="dlg-0" class="dialog-item" data-speaker-key="S1" style="--speaker-color: #3B82F6;">',
        "                    ",
        '                    <div class="speaker-header">',
        '                        <div class="speaker-tag" title="较可靠" data-confidence-level="较可靠" style="background-color: #3B82F6;">',
        "                            Alice",
        "                            ",
        "                        </div>",
        "                        ",
        "                    </div>",
        "                    ",
        '                    <div class="dialog-content">',
        "                        <p>Hello</p>",
        "                    </div>",
        "                </div>",
        "                ",
        "</div>",
    ])


def test_low_level_renders_guess_name_and_unverified_basis_from_serialized_shape(tmp_path):
    payload = {
        "dialogs": [{
            "segment_id": "seg_00000002_speaker2",
            "speaker": "说话人2",
            "speaker_id": "Speaker2",
            "text": "Hello",
        }],
        "speaker_mapping": {"Speaker2": "说话人2"},
        "speaker_inference_meta": {
            "Speaker2": {
                "confidence_level": "low",
                "guess_name": "Sam Altman",
                "basis": {
                    "evidence_type": "title_credit",
                    "quote": "@sama",
                    "role": "guest",
                    "rejection_reason": "name_not_verified",
                },
            },
        },
    }

    html = _render_payload(tmp_path, json.dumps(payload, ensure_ascii=False))

    assert 'data-speaker-key="Speaker2"' in html
    assert 'data-speaker-level="low"' not in html
    assert 'class="speaker-tag"' in html
    assert (
        '<span class="speaker-guess-hint" data-speaker-guess="true">'
        "可能是 Sam Altman</span>"
    ) in html
    assert 'title="依据：标题「@sama」；角色：嘉宾；未通过核对"' in html


def test_serialized_history_without_confidence_level_keeps_legacy_tag_bytes(tmp_path):
    payload = {
        "dialogs": [{"speaker": "Alice", "speaker_id": "S1", "text": "Hello"}],
        "speaker_mapping": {"S1": "Alice"},
        "speaker_inference_meta": {"S1": {"confidence": 0.8}},
    }

    html = _render_payload(tmp_path, json.dumps(payload, ensure_ascii=False))

    assert html == _legacy_html()


def test_serialized_valid_levels_render_each_label_badge_and_basis(tmp_path):
    payload = {
        "dialogs": [
            {"segment_id": "seg-high", "speaker": "木子", "speaker_id": "S1", "text": "one"},
            {"segment_id": "seg-medium", "speaker": "说话人1｜作者关联推测:John Collison", "speaker_id": "S2", "text": "two"},
            {"segment_id": "seg-low", "speaker": "说话人2", "speaker_id": "S3", "text": "three"},
            {"segment_id": "seg-none", "speaker": "说话人1", "speaker_id": "S4", "text": "four"},
        ],
        "speaker_mapping": {
            "S1": "木子",
            "S2": "说话人1｜作者关联推测:John Collison",
            "S3": "说话人2",
            "S4": "说话人1",
        },
        "speaker_inference_meta": {
            "S1": {"confidence_level": "high", "guess_name": "木子", "confidence": 0.99},
            "S2": {
                "confidence_level": "medium",
                "confidence": 0.99,
                "guess_name": "John Collison",
                "basis": {
                    "evidence_type": "author_host",
                    "quote": "John Collison",
                    "role": "host",
                },
            },
            "S3": {
                "confidence_level": "low",
                "confidence": 0.1,
                "guess_name": "Sam Altman",
                "basis": {
                    "evidence_type": "title_credit",
                    "quote": "@sama",
                    "role": "guest",
                },
            },
            "S4": {"confidence_level": "none", "confidence": 0.0},
        },
    }

    html = _render_payload(tmp_path, json.dumps(payload, ensure_ascii=False))
    tags = re.findall(r'<div class="speaker-tag"[^>]*>.*?</div>', html, re.DOTALL)

    assert len(tags) == 4
    assert "木子" in tags[0]
    assert 'data-confidence-level="high"' in tags[0]
    assert 'data-speaker-level=' not in tags[0]
    assert "speaker-pending" not in tags[0]
    medium_text = tags[1].split(">", 1)[1]
    assert "John Collison" in medium_text
    assert "说话人1｜作者关联推测:John Collison" not in medium_text
    assert 'title="说话人1｜作者关联推测:John Collison；依据：作者「John Collison」；角色：主持人"' in tags[1]
    assert 'data-speaker-level="medium">推测</span>' in tags[1]
    low_text = tags[2].split(">", 1)[1]
    assert "说话人2" in low_text
    assert "Sam Altman" in tags[2]
    assert 'speaker-guess-hint' in tags[2]
    assert 'data-speaker-level=' not in tags[2]
    assert 'title="依据：标题「@sama」；角色：嘉宾；未通过核对"' in tags[2]
    assert 'data-confidence-level="none"' in tags[3]
    assert 'data-speaker-status="pending"' not in tags[3]
    assert "待确认" not in tags[3]
    assert 'data-speaker-level=' not in tags[3]
    assert "较可靠" not in html
    assert "AI 推断" not in html


def test_confirmed_override_suppresses_level_badge(tmp_path):
    payload = {
        "dialogs": [{
            "segment_id": "seg-confirmed",
            "speaker": "木子",
            "speaker_id": "S1",
            "text": "Hello",
        }],
        "speaker_mapping": {"S1": "木子"},
        "segment_overrides": {
            "seg-confirmed": {"status": "confirmed"},
        },
        "speaker_inference_meta": {"S1": {"confidence_level": "high", "guess_name": "木子"}},
    }

    html = _render_payload(tmp_path, json.dumps(payload, ensure_ascii=False))

    assert 'data-override-status="confirmed"' in html
    assert 'speaker-override-confirmed' in html
    assert 'data-speaker-level=' not in html
    assert 'data-confidence-level="high"' in html


def test_override_name_takes_precedence_over_inference_level(tmp_path):
    payload = {
        "dialogs": [
            {"segment_id": "seg-medium", "speaker": "说话人1｜作者关联推测:John Collison", "speaker_id": "S1", "text": "one"},
            {"segment_id": "seg-low", "speaker": "说话人2", "speaker_id": "S2", "text": "two"},
            {"segment_id": "seg-none", "speaker": "说话人3", "speaker_id": "S3", "text": "three"},
        ],
        "speaker_mapping": {
            "S1": "说话人1｜作者关联推测:John Collison",
            "S2": "说话人2",
            "S3": "说话人3",
        },
        "segment_overrides": {
            "seg-medium": {"name": "张三", "status": "confirmed"},
            "seg-low": {"name": "李四", "status": "suspect"},
            "seg-none": {"name": "王五", "status": "suspect"},
        },
        "speaker_inference_meta": {
            "S1": {
                "confidence_level": "medium",
                "guess_name": "John Collison",
                "basis": {"evidence_type": "author_host", "quote": "John Collison", "role": "host"},
            },
            "S2": {
                "confidence_level": "low",
                "guess_name": "Sam Altman",
                "basis": {"evidence_type": "title_credit", "quote": "@sama", "rejection_reason": "name_not_verified"},
            },
            "S3": {"confidence_level": "none"},
        },
    }

    html = _render_payload(tmp_path, json.dumps(payload, ensure_ascii=False))
    tags = re.findall(r'<div class="speaker-tag"[^>]*>.*?</div>', html, re.DOTALL)

    assert len(tags) == 3
    medium_text = tags[0].split(">", 1)[1]
    assert "张三" in medium_text
    assert "John Collison" not in medium_text
    assert 'data-confidence-level="override"' in tags[0]
    assert 'data-speaker-level=' not in tags[0]
    assert 'data-speaker-status="pending"' not in tags[0]
    assert "可能是" not in tags[0]
    assert 'data-override-status="confirmed"' in tags[0]
    assert "依据：作者「John Collison」；角色：主持人" in tags[0]
    assert "说话人1｜作者关联推测:John Collison" not in tags[0]

    assert "李四" in tags[1]
    assert "Sam Altman" not in tags[1]
    assert "可能是" not in tags[1]
    assert "未通过核对" not in tags[1]
    assert 'data-confidence-level="override"' in tags[1]
    assert 'data-speaker-level=' not in tags[1]
    assert 'data-speaker-status="pending"' not in tags[1]
    assert 'data-override-status="suspect"' in tags[1]

    assert "王五" in tags[2]
    assert 'data-confidence-level="override"' in tags[2]
    assert 'data-speaker-level=' not in tags[2]
    assert 'data-speaker-status="pending"' not in tags[2]
    assert 'data-speaker-level=' not in tags[2]
    assert 'data-override-status="suspect"' in tags[2]


def test_level_guess_and_basis_values_are_escaped_in_text_and_attributes(tmp_path):
    payload = {
        "dialogs": [{"speaker": "说话人2", "speaker_id": "S1", "text": "Hello"}],
        "speaker_mapping": {"S1": "说话人2"},
        "speaker_inference_meta": {
            "S1": {
                "confidence_level": "low",
                "guess_name": "<script>x</script>",
                "basis": {
                    "evidence_type": "title_credit",
                    "quote": '" onmouseover="bad&<',
                    "rejection_reason": 'bad" data-injected="true',
                },
            },
        },
    }

    html = _render_payload(tmp_path, json.dumps(payload, ensure_ascii=False))

    assert "&lt;script&gt;x&lt;/script&gt;" in html
    assert "<script>x</script>" not in html
    assert '&quot; onmouseover=&quot;bad&amp;&lt;' in html
    assert 'data-rejection-reason="bad&quot; data-injected=&quot;true"' in html
    assert ' data-injected="true"' not in html


def test_english_low_level_uses_localized_name_and_badge(tmp_path):
    payload = {
        "dialogs": [{"speaker": "Speaker 2", "speaker_id": "S1", "text": "Hello"}],
        "speaker_mapping": {"S1": "Speaker 2"},
        "speaker_inference_meta": {
            "S1": {
                "confidence_level": "low",
                "guess_name": "Sam Altman",
                "basis": {
                    "evidence_type": "title_credit",
                    "quote": "@sama",
                    "role": "guest",
                },
            },
        },
    }

    html = _render_payload(tmp_path, json.dumps(payload), language="en")

    assert "Speaker 2" in html
    assert (
        '<span class="speaker-guess-hint" data-speaker-guess="true">'
        "possibly Sam Altman</span>"
    ) in html
    assert 'data-speaker-level=' not in html
    assert 'title="Basis: title &quot;@sama&quot;; role: guest; not verified"' in html


def test_each_basis_evidence_type_uses_a_localized_label(tmp_path):
    evidence_types = [
        "dialog_address",
        "title_credit",
        "author_host",
        "description_roster",
    ]
    payload = {
        "dialogs": [
            {"speaker": f"Name {index}", "speaker_id": f"S{index}", "text": "Hello"}
            for index in range(4)
        ],
        "speaker_mapping": {f"S{index}": f"Name {index}" for index in range(4)},
        "speaker_inference_meta": {
            f"S{index}": {
                "confidence_level": "high",
                "basis": {"evidence_type": evidence_type, "quote": f"Quote {index}"},
            }
            for index, evidence_type in enumerate(evidence_types)
        },
    }

    html = _render_payload(tmp_path, json.dumps(payload, ensure_ascii=False))
    tags = re.findall(r'<div class="speaker-tag"[^>]*>.*?</div>', html, re.DOTALL)

    assert '依据：对话称呼「Quote 0」' in tags[0]
    assert '依据：标题「Quote 1」' in tags[1]
    assert '依据：作者「Quote 2」' in tags[2]
    assert '依据：简介名单「Quote 3」' in tags[3]


def test_unknown_confidence_level_uses_exact_legacy_markup(tmp_path):
    for index, invalid_level in enumerate(("future-level", [], {})):
        case_dir = tmp_path / str(index)
        case_dir.mkdir()
        payload = {
            "dialogs": [{"speaker": "Alice", "speaker_id": "S1", "text": "Hello"}],
            "speaker_mapping": {"S1": "Alice"},
            "speaker_inference_meta": {
                "S1": {"confidence_level": invalid_level, "confidence": 0.8},
            },
        }

        html = _render_payload(case_dir, json.dumps(payload, ensure_ascii=False))

        assert html == _legacy_html()


def test_high_dual_evidence_alias_shows_short_dialog_name(tmp_path):
    """双证据异名：正文主显对话称短名，完整推断串只收进悬停 title。"""
    payload = {
        "dialogs": [{
            "segment_id": "seg-a",
            "speaker": "说话人1｜作者关联推测:张小珺｜对话称:小俊",
            "speaker_id": "Speaker1",
            "text": "Hello",
        }],
        "speaker_mapping": {"Speaker1": "说话人1｜作者关联推测:张小珺｜对话称:小俊"},
        "speaker_inference_meta": {
            "Speaker1": {
                "confidence_level": "high",
                "guess_name": "小俊",
                "basis": {
                    "evidence_type": "dialog_address",
                    "quote": "小俊",
                    "role": None,
                    "rejection_reason": None,
                },
            },
        },
    }

    html = _render_payload(tmp_path, json.dumps(payload, ensure_ascii=False))
    tag = re.findall(r'<div class="speaker-tag"[^>]*>.*?</div>', html, re.DOTALL)[0]
    text = tag.split(">", 1)[1]

    assert "小俊" in text
    assert "作者关联推测" not in text
    assert "作者关联推测" in tag
    assert 'data-speaker-level=' not in tag
    assert 'data-confidence-level="high"' in tag
    assert 'data-speaker-key="Speaker1"' in html
    assert "--speaker-color: #3B82F6;" in html


def test_roster_renders_main_speakers_ordered_by_segment_share(tmp_path):
    """多人顶部总览条：按段数降序排主要说话人，data-copy-exclude 防混入复制。"""
    payload = {
        "dialogs": [
            {"speaker": "说话人1", "speaker_id": "S1", "text": "1"},
            {"speaker": "说话人1", "speaker_id": "S1", "text": "2"},
            {"speaker": "说话人1", "speaker_id": "S1", "text": "3"},
            {"speaker": "说话人2", "speaker_id": "S2", "text": "4"},
            {"speaker": "说话人2", "speaker_id": "S2", "text": "5"},
            {"speaker": "说话人3", "speaker_id": "S3", "text": "6"},
        ],
        "speaker_mapping": {"S1": "说话人1", "S2": "说话人2", "S3": "说话人3"},
        "speaker_inference_meta": {
            "S1": {"confidence_level": "none"},
            "S2": {
                "confidence_level": "medium",
                "guess_name": "Alice",
                "basis": {"evidence_type": "author_host", "quote": "Alice", "role": "host"},
            },
            "S3": {"confidence_level": "low", "guess_name": "Bob"},
        },
    }

    html = _render_payload(tmp_path, json.dumps(payload, ensure_ascii=False))
    roster = html[html.index('<div class="speaker-roster"'):html.index('<div class="dialog-container">')]

    assert html.index("speaker-roster") < html.index("dialog-container")
    assert 'data-copy-exclude="true"' in roster
    assert roster.index('data-speaker-key="S1"') < roster.index('data-speaker-key="S2"')
    assert roster.index('data-speaker-key="S2"') < roster.index('data-speaker-key="S3"')
    assert '<span class="roster-name">说话人1</span>' in roster
    assert '<span class="roster-share">50%</span>' in roster
    assert '<span class="roster-share">33%</span>' in roster
    assert 'data-speaker-level="medium">推测</span>' in roster
    assert 'data-roster-all="true"' in roster
    assert "全部" in roster


def test_roster_collapses_long_tail_and_greys_edge_speakers(tmp_path):
    """10 说话人：前 8 位主色板按段数分配，第 9 位起统一中性灰并收口。"""
    dialogs = [{"speaker": "说话人1", "speaker_id": "S1", "text": "main"}] * 5
    dialogs += [
        {"speaker": f"说话人{index}", "speaker_id": f"S{index}", "text": "tail"}
        for index in range(2, 11)
    ]
    payload = {
        "dialogs": dialogs,
        "speaker_mapping": {f"S{index}": f"说话人{index}" for index in range(1, 11)},
        "speaker_inference_meta": {
            f"S{index}": {"confidence_level": "none"} for index in range(1, 11)
        },
    }

    html = _render_payload(tmp_path, json.dumps(payload, ensure_ascii=False))
    roster = html[html.index('<div class="speaker-roster"'):html.index('<div class="dialog-container">')]

    assert "其余 2 位" in roster
    assert "--speaker-color: #F97316;" in roster  # 第 8 位仍拿主色板末位
    assert 'data-speaker-key="S9" style="--speaker-color: #64748B;"' in html
    assert 'data-speaker-key="S10" style="--speaker-color: #64748B;"' in html
    assert 'data-speaker-key="S8" style="--speaker-color: #F97316;"' in html


def test_roster_omitted_for_single_speaker(tmp_path):
    payload = {
        "dialogs": [{"speaker": "Alice", "speaker_id": "S1", "text": "Hello"}],
        "speaker_inference_meta": {"S1": {"confidence_level": "high", "guess_name": "Alice"}},
    }

    html = _render_payload(tmp_path, json.dumps(payload, ensure_ascii=False))

    assert "speaker-roster" not in html


def test_plain_dialog_colors_follow_segment_count(tmp_path):
    """普通文本对话渲染同样主角优先：段数多者拿首色。"""
    dialog_text = "知白：第一条。\n少楠：第二条。\n少楠：第三条。\n少楠：第四条。"

    html = DialogRenderer().render_dialog_html(dialog_text)

    assert '<div class="dialog-item" data-speaker-key="知白" style="--speaker-color: #10B981;">' in html
    assert '<div class="dialog-item" data-speaker-key="少楠" style="--speaker-color: #3B82F6;">' in html
    assert "background-color" not in html
