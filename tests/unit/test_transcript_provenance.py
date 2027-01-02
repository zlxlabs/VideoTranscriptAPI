"""Tests for #597 transcript provenance: sidecar meta read-through and view label."""

from __future__ import annotations

import json
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import jinja2
import pytest

from video_transcript_api.api.services import transcription as transcription_facade
from video_transcript_api.api.services.transcription_asr_runner import (
    _run_standard_download_and_asr,
)
from video_transcript_api.api.services.transcription_youtube_fast_path import (
    _run_youtube_api_fast_path,
)
from video_transcript_api.api.services.view_token_resolver import (
    ViewTokenResolver,
    resolve_transcript_provenance,
)
from video_transcript_api.cache.cache_manager import CacheManager
from video_transcript_api.downloaders.subtitle_types import SubtitleResult
from video_transcript_api.i18n import t, ui_language_scope
from video_transcript_api.utils.rendering.i18n_jinja import install_i18n

PROJECT_ROOT = Path(__file__).resolve().parents[2]
TEMPLATES_DIR = PROJECT_ROOT / "src" / "web" / "templates"


@pytest.fixture
def cm(tmp_path):
    manager = CacheManager(cache_dir=str(tmp_path / "cache"))
    yield manager
    manager.close()


def _render_view_html(view_data, language="zh-CN"):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(TEMPLATES_DIR)), autoescape=True)
    env.globals["asset_v"] = "test"
    install_i18n(env)
    ctx = {
        "title": view_data.get("title") or "Title",
        "platform": view_data.get("platform") or "bilibili",
        "url": view_data.get("url") or "https://example.com",
        "summary_html": "<p>Summary</p>",
        "summary_state": "generated",
        "calibrated_html": f"<p>{view_data.get('transcript', '')}</p>",
        "stats": {"original_length": 10, "calibrated_length": 10, "summary_length": 5},
        "deep_read_prompt_presets": [],
        "share_card": None,
        "og_image_url": None,
        **view_data,
        "language_switch_zh": f"/view/{view_data.get('view_token', 'test-token')}?lang=zh-CN",
        "language_switch_en": f"/view/{view_data.get('view_token', 'test-token')}?lang=en",
        "ui_language": language,
    }
    with ui_language_scope(language):
        return env.get_template("transcript.html").render(**ctx)


def _make_view_token(cm, platform, media_id, *, use_speaker=False):
    task = cm.create_task(
        url=f"https://example.com/{platform}/{media_id}",
        platform=platform,
        media_id=media_id,
        use_speaker_recognition=use_speaker,
    )
    cm.update_task_status(task["task_id"], "success", platform=platform, media_id=media_id)
    return task["view_token"]


class TestResolveTranscriptProvenance:
    @pytest.mark.parametrize(
        "snapshot,platform,speaker,expected",
        [
            ({"transcript_meta": {"source": "bilibili_wbi", "subtitle_is_ai": True}}, "bilibili", False, "bilibili_ai_subtitle"),
            ({"transcript_meta": {"source": "bilibili_wbi", "subtitle_is_ai": False}}, "bilibili", False, "bilibili_subtitle"),
            ({"transcript_meta": {"source": "bilibili_subtitle", "subtitle_is_ai": True}}, "bilibili", False, "bilibili_ai_subtitle"),
            ({"transcript_meta": {"source": "bilibili_subtitle"}}, "bilibili", False, "bilibili_subtitle"),
            ({"transcript_meta": {"source": "youtube_subtitle"}}, "youtube", False, "youtube_subtitle"),
            ({"transcript_meta": {"source": "asr_capswriter"}}, "youtube", False, "asr"),
            ({"transcript_meta": {"source": "asr_funasr"}}, "bilibili", False, "asr_speaker"),
            ({"transcript_type": "funasr"}, "bilibili", False, "asr_speaker"),
            ({"transcript_type": "capswriter"}, "bilibili", True, "asr_speaker"),
            ({"transcript_type": "capswriter", "transcript_meta": {"has_capswriter_signature": True}}, "youtube", False, "asr"),
            ({"transcript_type": "capswriter"}, "local_upload", False, "asr"),
            # Undistinguishable early history: no source and no structural signature.
            ({"transcript_type": "capswriter"}, "generic", False, None),
            ({"transcript_type": "capswriter"}, "douyin", False, None),
            ({"transcript_type": "capswriter"}, "xiaoyuzhou", False, None),
            ({"transcript_type": "capswriter"}, "bilibili", False, None),
            ({"transcript_type": "capswriter"}, "youtube", False, None),
            ({"transcript_type": "capswriter", "transcript_meta": {"has_capswriter_signature": False}}, "youtube", False, None),
            ({}, "bilibili", False, None),
            ({"transcript_meta": None, "transcript_type": "capswriter"}, "bilibili", False, None),
            # Explicit source wins over structural heuristics.
            ({"transcript_type": "capswriter", "transcript_meta": {"source": "youtube_subtitle", "has_capswriter_signature": True}}, "youtube", False, "youtube_subtitle"),
        ],
    )
    def test_mapping(self, snapshot, platform, speaker, expected):
        assert resolve_transcript_provenance(snapshot, platform, speaker) == expected

    @pytest.mark.parametrize(
        "snapshot,platform,speaker",
        [
            ({"transcript_type": "capswriter", "transcript_meta": {"source": "platform_subtitle"}}, "generic", False),
            ({"transcript_type": "capswriter", "transcript_meta": {"source": "platform_subtitle"}}, "xiaoyuzhou", True),
            ({"transcript_type": "funasr", "transcript_meta": {"source": "unknown_explicit"}}, "bilibili", True),
        ],
    )
    def test_unknown_explicit_source_never_falls_through_to_asr(self, snapshot, platform, speaker):
        assert resolve_transcript_provenance(snapshot, platform, speaker) is None


class TestArtifactStoreTranscriptMeta:
    def test_source_only_sidecar_survives_and_reads_back(self, cm):
        res = cm.save_cache(
            platform="youtube",
            url="https://www.youtube.com/watch?v=yt-no-seg",
            media_id="yt-no-seg",
            use_speaker_recognition=False,
            transcript_data="YouTube plain subtitle text",
            transcript_type="capswriter",
            extra_json_data={"source": "youtube_subtitle"},
        )
        assert res is not None
        gen_dir = Path(cm.cache_dir) / res["files_loc"]
        on_disk = json.loads((gen_dir / "transcript_capswriter.json").read_text(encoding="utf-8"))
        assert on_disk == {"source": "youtube_subtitle"}

        cached = cm.get_cache_strict("youtube", "yt-no-seg", use_speaker_recognition=False)
        assert cached["transcript_meta"]["source"] == "youtube_subtitle"
        assert cached["transcript_meta"]["has_capswriter_signature"] is False
        assert not cached.get("segments")
        assert resolve_transcript_provenance(cached, "youtube", False) == "youtube_subtitle"

    def test_bilibili_ai_sidecar_preserves_segments_and_meta(self, cm):
        segments = [{"start_time": 0.0, "end_time": 1.5, "text": "第一句"}, {"start_time": 1.5, "end_time": 3.0, "text": "第二句"}]
        cm.save_cache(
            platform="bilibili",
            url="https://www.bilibili.com/video/BV1ai",
            media_id="BV1ai",
            use_speaker_recognition=False,
            transcript_data="第一句第二句",
            transcript_type="capswriter",
            extra_json_data={"segments": segments, "source": "bilibili_wbi", "subtitle_lan": "zh-CN", "subtitle_is_ai": True},
        )
        cached = cm.get_cache_strict("bilibili", "BV1ai", use_speaker_recognition=False)
        assert len(cached["segments"]) == 2
        assert cached["transcript_meta"] == {
            "source": "bilibili_wbi",
            "subtitle_is_ai": True,
            "subtitle_lan": "zh-CN",
            "has_capswriter_signature": False,
        }
        assert resolve_transcript_provenance(cached, "bilibili", False) == "bilibili_ai_subtitle"

    def test_legacy_capswriter_signature_and_legacy_subtitle(self, cm):
        legacy_caps = {
            "task_id": "legacy-task",
            "file_name": "audio.wav",
            "duration": 12.0,
            "segments": [{"start_time": 0.0, "end_time": 2.0, "text": "legacy asr"}],
            "created_at": "2026-01-01T00:00:00",
            "processing_time": 1.2,
            "error": None,
        }
        cm.save_cache(
            platform="bilibili", url="https://example.com/bv-old-asr", media_id="bv-old-asr",
            use_speaker_recognition=False, transcript_data="legacy asr",
            transcript_type="capswriter", extra_json_data=legacy_caps,
        )
        cached = cm.get_cache_strict("bilibili", "bv-old-asr", use_speaker_recognition=False)
        assert cached["transcript_meta"]["has_capswriter_signature"] is True
        assert resolve_transcript_provenance(cached, "bilibili", False) == "asr"

        cm.save_cache(
            platform="youtube", url="https://example.com/yt-old-sub", media_id="yt-old-sub",
            use_speaker_recognition=False, transcript_data="old subtitle",
            transcript_type="capswriter",
            extra_json_data={"segments": [{"start_time": 0, "end_time": 1, "text": "old subtitle"}]},
        )
        legacy_sub = cm.get_cache_strict("youtube", "yt-old-sub", use_speaker_recognition=False)
        assert legacy_sub["transcript_meta"]["has_capswriter_signature"] is False
        assert "source" not in legacy_sub["transcript_meta"]
        assert resolve_transcript_provenance(legacy_sub, "youtube", False) is None

    def test_funasr_generation_and_cross_boundary_render(self, cm):
        cm.save_cache(
            platform="xiaoyuzhou", url="https://example.com/funasr-1", media_id="funasr-1",
            use_speaker_recognition=True, transcript_data={"segments": [{"text": "speaker text", "speaker": "spk0"}]},
            transcript_type="funasr",
        )
        cached = cm.get_cache_strict("xiaoyuzhou", "funasr-1", use_speaker_recognition=True)
        assert cached["transcript_type"] == "funasr"
        assert resolve_transcript_provenance(cached, "xiaoyuzhou", True) == "asr_speaker"

        token = _make_view_token(cm, "xiaoyuzhou", "funasr-1", use_speaker=True)
        view_data = ViewTokenResolver(cm).get_view_data_by_token(token)
        assert view_data["transcript_provenance"] == "asr_speaker"
        assert view_data["transcript_source"] == "original"
        assert view_data["llm_config"] is None
        html = _render_view_html(view_data, "en")
        assert "Transcript Source" in html
        assert "Speech Transcription (Speaker Diarization)" in html
        assert "capswriter" not in html

    def test_cross_boundary_bilibili_render_and_hidden_legacy(self, cm):
        cm.save_cache(
            platform="bilibili", url="https://example.com/bv-ai", media_id="bv-ai",
            use_speaker_recognition=False, transcript_data="AI subtitle body",
            transcript_type="capswriter",
            extra_json_data={"source": "bilibili_wbi", "subtitle_is_ai": True, "subtitle_lan": "zh-CN"},
        )
        token = _make_view_token(cm, "bilibili", "bv-ai")
        view_data = ViewTokenResolver(cm).get_view_data_by_token(token)
        assert view_data["transcript_provenance"] == "bilibili_ai_subtitle"
        assert view_data["llm_config"] is None

        zh_html = _render_view_html(view_data, "zh-CN")
        assert "处理信息" in zh_html
        grid = zh_html.split('<div class="llm-config-grid">', 1)[1].split("</div>", 1)[0]
        assert "转录信源" in grid and "B 站 AI 字幕" in grid
        assert "bilibili_wbi" not in zh_html
        en_html = _render_view_html(view_data, "en")
        assert "Bilibili AI Subtitles" in en_html

        cm.save_cache(
            platform="bilibili", url="https://example.com/bv-legacy", media_id="bv-legacy",
            use_speaker_recognition=False, transcript_data="old text",
            transcript_type="capswriter", extra_json_data=None,
        )
        legacy_token = _make_view_token(cm, "bilibili", "bv-legacy")
        legacy_view = ViewTokenResolver(cm).get_view_data_by_token(legacy_token)
        assert legacy_view["transcript_provenance"] is None
        legacy_html = _render_view_html(legacy_view, "zh-CN")
        assert 'class="llm-config-details"' not in legacy_html

    def test_i18n_provenance_keys_symmetric(self):
        with ui_language_scope("zh-CN"):
            zh = {k: t(k) for k in (
                "web.transcript.provenance_label",
                "web.transcript.provenance_bilibili_ai_subtitle",
                "web.transcript.provenance_bilibili_subtitle",
                "web.transcript.provenance_youtube_subtitle",
                "web.transcript.provenance_asr_speaker",
                "web.transcript.provenance_asr",
            )}
        with ui_language_scope("en"):
            en = {k: t(k) for k in zh}
        assert zh["web.transcript.provenance_bilibili_ai_subtitle"] == "B 站 AI 字幕"
        assert en["web.transcript.provenance_bilibili_ai_subtitle"] == "Bilibili AI Subtitles"
        assert all(zh.values()) and all(en.values())


class _FakeTracker:
    def track(self, _name):
        return nullcontext()

    def set_media_duration(self, _d):
        return None

    def observation(self):
        return {}


def _patch_asr_common(monkeypatch, cm, tmp_path):
    monkeypatch.setattr(transcription_facade, "cache_manager", cm)
    monkeypatch.setattr(transcription_facade, "_ensure_audio_track", lambda _p: 12.0)
    monkeypatch.setattr(transcription_facade, "_handoff_to_llm_stage", lambda *a, **k: None)
    from video_transcript_api.utils.notifications import slow_alert
    monkeypatch.setattr(slow_alert, "duration_known", lambda *a, **k: None)
    audio = tmp_path / "audio.m4a"
    audio.write_bytes(b"audio")
    task_dir = tmp_path / "task_tmp"
    task_dir.mkdir(exist_ok=True)
    monkeypatch.setattr(
        transcription_facade, "get_temp_manager",
        lambda: SimpleNamespace(get_task_dir=lambda _tid: str(task_dir)),
    )
    return audio, task_dir


class TestRunnerProvenanceWrite:
    def test_youtube_fast_path_subtitle_without_segments(self, monkeypatch, cm, tmp_path):
        _patch_asr_common(monkeypatch, cm, tmp_path)
        cls = type("YoutubeDownloader", (), {
            "use_api_server": True,
            "fetch_for_transcription": lambda self, u, s: {
                "video_id": "ytfast1", "video_title": "t", "author": "a", "description": "d",
                "platform": "youtube", "need_transcription": False,
                "transcript": "fast subtitle body", "transcript_segments": None,
            },
        })
        out = _run_youtube_api_fast_path(
            task_id="t-yt-fast-sub", url="https://www.youtube.com/watch?v=ytfast1",
            display_url="https://www.youtube.com/watch?v=ytfast1", download_url=None,
            metadata_override=None, metadata_downloader=cls(), has_separate_download_url=False,
            use_speaker_recognition=False, processing_options={}, wechat_webhook=None,
            notification_channel=None, notification_webhooks={}, tracker=_FakeTracker(),
            task_notifier=None, _finalize_presentation_fields=lambda t, a, d: (t, a, d),
            _fail_task_and_notify=lambda msg, **k: {"status": "failed", "message": msg},
            _facade=transcription_facade,
        )
        assert out["status"] == "success"
        cached = cm.get_cache_strict("youtube", "ytfast1", use_speaker_recognition=False)
        assert cached["transcript_meta"]["source"] == "youtube_subtitle"
        assert resolve_transcript_provenance(cached, "youtube", False) == "youtube_subtitle"

    def test_youtube_fast_path_capswriter_without_sidecar_data(self, monkeypatch, cm, tmp_path):
        audio, _ = _patch_asr_common(monkeypatch, cm, tmp_path)
        monkeypatch.setattr(
            transcription_facade, "Transcriber",
            lambda **k: SimpleNamespace(transcribe=lambda *a, **kw: {"transcript": "yt asr text"}),
        )
        cls = type("YoutubeDownloader", (), {
            "use_api_server": True,
            "fetch_for_transcription": lambda self, u, s: {
                "video_id": "ytfastasr", "video_title": "t", "author": "a", "description": "d",
                "platform": "youtube", "need_transcription": True, "audio_path": str(audio),
            },
        })
        out = _run_youtube_api_fast_path(
            task_id="t-yt-fast-asr", url="https://www.youtube.com/watch?v=ytfastasr",
            display_url="https://www.youtube.com/watch?v=ytfastasr", download_url=None,
            metadata_override=None, metadata_downloader=cls(), has_separate_download_url=False,
            use_speaker_recognition=False, processing_options={}, wechat_webhook=None,
            notification_channel=None, notification_webhooks={}, tracker=_FakeTracker(),
            task_notifier=None, _finalize_presentation_fields=lambda t, a, d: (t, a, d),
            _fail_task_and_notify=lambda msg, **k: {"status": "failed", "message": msg},
            _facade=transcription_facade,
        )
        assert out["status"] == "success"
        cached = cm.get_cache_strict("youtube", "ytfastasr", use_speaker_recognition=False)
        assert cached["transcript_meta"]["source"] == "asr_capswriter"
        assert resolve_transcript_provenance(cached, "youtube", False) == "asr"

    def _run_standard(self, platform, media_id, temp_dir, **overrides):
        kwargs = dict(
            task_id=f"t-std-{media_id}", url=f"https://example.com/{media_id}",
            display_url=f"https://example.com/{media_id}", parse_url=f"https://example.com/{media_id}",
            download_url=None, platform=platform, video_id=media_id, media_id=media_id,
            video_title="title", author="author", description="", use_speaker_recognition=False,
            wechat_webhook=None, notification_channel=None, notification_webhooks={},
            processing_options={}, tracker=_FakeTracker(), task_notifier=None,
            is_generic_downloader=False, is_from_generic=False, has_separate_download_url=False,
            metadata_downloader=None, download_downloader=None, download_info_obj=None,
            local_media_path=None, temp_manager=SimpleNamespace(get_task_dir=lambda _t: str(temp_dir)),
            _finalize_presentation_fields=lambda t, a, d: (t, a, d),
            _fail_task_and_notify=lambda msg, **k: {"status": "failed", "message": msg},
        )
        kwargs.update(overrides)
        return _run_standard_download_and_asr(_facade=transcription_facade, **kwargs)

    def test_standard_runner_bilibili_youtube_subtitle_and_capswriter_asr(self, monkeypatch, cm, tmp_path):
        audio, task_dir = _patch_asr_common(monkeypatch, cm, tmp_path)
        bili_dl = SimpleNamespace(
            get_subtitle_result=lambda u: SubtitleResult(
                text="bili sub", segments=[{"start_time": 0, "end_time": 1, "text": "bili sub"}],
                metadata={"source": "bilibili_wbi", "subtitle_lan": "zh-CN", "subtitle_is_ai": True},
            )
        )
        assert self._run_standard("bilibili", "BVstd1", task_dir, metadata_downloader=bili_dl)["status"] == "success"
        bili_cache = cm.get_cache_strict("bilibili", "BVstd1", use_speaker_recognition=False)
        assert resolve_transcript_provenance(bili_cache, "bilibili", False) == "bilibili_ai_subtitle"

        yt_dl = SimpleNamespace(get_subtitle_result=lambda u: SubtitleResult(text="yt sub text"))
        assert self._run_standard(
            "youtube", "ytstd1", task_dir, metadata_downloader=yt_dl,
            metadata_obj=SimpleNamespace(title="Existing title", description="Existing description"),
        )["status"] == "success"
        yt_cache = cm.get_cache_strict("youtube", "ytstd1", use_speaker_recognition=False)
        assert yt_cache["transcript_meta"]["source"] == "youtube_subtitle"
        assert resolve_transcript_provenance(yt_cache, "youtube", False) == "youtube_subtitle"

        # CapsWriter ASR with existing funasr_json_data keeps segments and gains source.
        existing_sidecar = {"segments": [{"start_time": 0, "end_time": 1, "text": "asr cue"}]}
        monkeypatch.setattr(
            transcription_facade, "Transcriber",
            lambda **k: SimpleNamespace(transcribe=lambda *a, **kw: {"transcript": "asr body", "funasr_json_data": dict(existing_sidecar)}),
        )
        info = SimpleNamespace(downloaded=True, local_file=str(audio), download_url=None, filename="audio.m4a")
        assert self._run_standard("generic", "genasr1", task_dir, download_info_obj=info)["status"] == "success"
        asr_cache = cm.get_cache_strict("generic", "genasr1", use_speaker_recognition=False)
        assert asr_cache["transcript_meta"]["source"] == "asr_capswriter"
        assert asr_cache["transcript_meta"]["has_capswriter_signature"] is False
        assert asr_cache["segments"][0]["text"] == "asr cue"
        assert resolve_transcript_provenance(asr_cache, "generic", False) == "asr"
        assert existing_sidecar == {"segments": [{"start_time": 0, "end_time": 1, "text": "asr cue"}]}

        # CapsWriter ASR without funasr_json_data still writes source-only sidecar.
        monkeypatch.setattr(
            transcription_facade, "Transcriber",
            lambda **k: SimpleNamespace(transcribe=lambda *a, **kw: {"transcript": "plain asr"}),
        )
        assert self._run_standard("douyin", "dyasr1", task_dir, download_info_obj=info)["status"] == "success"
        dy_cache = cm.get_cache_strict("douyin", "dyasr1", use_speaker_recognition=False)
        assert dy_cache["transcript_meta"]["source"] == "asr_capswriter"
        assert resolve_transcript_provenance(dy_cache, "douyin", False) == "asr"

        # FunASR speaker ASR writes transcript_funasr.json and resolves to asr_speaker.
        monkeypatch.setattr(
            transcription_facade, "FunASRSpeakerClient",
            lambda: SimpleNamespace(transcribe_sync=lambda p: {"formatted_text": "funasr text", "transcription_result": {"segments": [{"text": "funasr text", "speaker": "0"}]}}),
        )
        assert self._run_standard("generic", "funstd1", task_dir, download_info_obj=info, use_speaker_recognition=True)["status"] == "success"
        fun_cache = cm.get_cache_strict("generic", "funstd1", use_speaker_recognition=True)
        assert fun_cache["transcript_type"] == "funasr"
        assert resolve_transcript_provenance(fun_cache, "generic", True) == "asr_speaker"

    def test_generic_youtube_subtitle_and_unknown_platform_subtitle_not_asr(self, monkeypatch, cm, tmp_path):
        _, task_dir = _patch_asr_common(monkeypatch, cm, tmp_path)
        yt_cls = type("YoutubeDownloader", (), {
            "get_subtitle_result": lambda self, u: SubtitleResult(text="yt sub via generic", segments=None),
        })
        out = self._run_standard("generic", "gentyt1", task_dir, metadata_downloader=yt_cls())
        assert out["status"] == "success"
        yt_cache = cm.get_cache_strict("generic", "gentyt1", use_speaker_recognition=False)
        assert yt_cache["transcript_meta"]["source"] == "youtube_subtitle"
        assert resolve_transcript_provenance(yt_cache, "generic", False) == "youtube_subtitle"

        other_dl = SimpleNamespace(get_subtitle_result=lambda u: SubtitleResult(text="other sub", segments=None))
        out2 = self._run_standard("douyin", "dysub1", task_dir, metadata_downloader=other_dl)
        assert out2["status"] == "success"
        other_cache = cm.get_cache_strict("douyin", "dysub1", use_speaker_recognition=False)
        assert other_cache["transcript_meta"]["source"] == "platform_subtitle"
        assert resolve_transcript_provenance(other_cache, "douyin", False) is None

