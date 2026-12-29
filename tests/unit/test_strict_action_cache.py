from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from video_transcript_api.api.services.view_token_resolver import ViewTokenResolver
from video_transcript_api.cache.artifact_store import CacheGenerationCorruptError
from video_transcript_api.cache.cache_manager import CacheManager
from video_transcript_api.errors import StorageReadError
from video_transcript_api.utils.llm_status import SummaryStatus

_ENDPOINTS = (
    "/api/recalibrate",
    "/api/resummarize",
    "/api/generate_notes",
    "/api/edit_metadata",
)
_DECLARED_FIELDS = {
    "/api/recalibrate": ("llm_status", "llm_summary"),
    "/api/resummarize": ("llm_calibrated", "llm_status", "llm_processed"),
    "/api/generate_notes": ("llm_status", "llm_chapters", "llm_calibrated"),
    "/api/edit_metadata": (),
}


@pytest.fixture
def cm(tmp_path):
    manager = CacheManager(str(tmp_path / "cache"))
    yield manager
    manager.close()


def _client(monkeypatch, cm):
    from video_transcript_api.api.context import install_api_error_handlers
    from video_transcript_api.api.routes import metadata as metadata_route
    from video_transcript_api.api.routes import tasks as tasks_route
    from video_transcript_api.api.services.transcription import verify_token

    user_manager = MagicMock()
    user_manager.check_permission.return_value = True
    for module in (tasks_route, metadata_route):
        monkeypatch.setattr(module, "user_manager", user_manager)
        monkeypatch.setattr(module, "cache_manager", cm)
        monkeypatch.setattr(module, "audit_logger", MagicMock())
    app = FastAPI()
    install_api_error_handlers(app)
    app.include_router(tasks_route.router)
    app.include_router(metadata_route.router)
    app.dependency_overrides[verify_token] = lambda: {
        "user_id": "owner",
        "api_key": "sk-owner",
        "is_legacy": False,
    }
    return TestClient(app)


def _seed(cm):
    task = cm.create_task(
        url="https://www.youtube.com/watch?v=strict559",
        platform="youtube",
        media_id="strict559",
        submitted_by="owner",
    )
    saved = cm.save_cache(
        platform="youtube",
        url="https://www.youtube.com/watch?v=strict559",
        media_id="strict559",
        use_speaker_recognition=False,
        transcript_data="hello transcript body",
        transcript_type="capswriter",
        title="Original Title",
        author="Original Author",
    )
    cm.save_llm_status(
        platform="youtube",
        media_id="strict559",
        use_speaker_recognition=False,
        expected_files_loc=saved["files_loc"],
        summary_status=SummaryStatus.GENERATED,
    )
    active = cm.get_cache("youtube", "strict559", exact_variant=True)
    assert active["lineage"] == saved["files_loc"]
    return task["view_token"], cm.cache_dir / active["files_loc"]


def _post(client, path, token):
    body = {"view_token": token}
    if path == "/api/edit_metadata":
        body["title"] = "Renamed"
    return client.post(path, json=body)


def _task_count(cm):
    with cm._get_cursor() as cursor:
        return cursor.execute("SELECT COUNT(*) FROM task_status").fetchone()[0]


def _titles(cm):
    with cm._get_cursor() as cursor:
        return [row[0] for row in cursor.execute("SELECT title FROM video_cache ORDER BY id")]


def _assert_unavailable(response, generation):
    assert response.status_code == 503
    assert response.json()["error_code"] == "service_unavailable"
    assert str(generation) not in response.text
    assert "STORAGE_READ_FAILED" not in response.text

def test_storage_fault_is_503_and_miss_stays_404(cm, monkeypatch):
    token, generation = _seed(cm)
    client = _client(monkeypatch, cm)
    tasks_before = _task_count(cm)
    titles_before = _titles(cm)
    (generation / "llm_status.json").write_text("{", encoding="utf-8")
    with client:
        for path in _ENDPOINTS:
            _assert_unavailable(_post(client, path, token), generation)
        assert _task_count(cm) == tasks_before
        assert _titles(cm) == titles_before

        (generation / "llm_status.json").write_text("{}", encoding="utf-8")
        (generation / "transcript_capswriter.txt").unlink()
        for path in _ENDPOINTS:
            _assert_unavailable(_post(client, path, token), generation)
        assert _task_count(cm) == tasks_before

        with cm._get_cursor() as cursor:
            cursor.execute("DELETE FROM video_cache")
        for path in _ENDPOINTS:
            missing = _post(client, path, token)
            assert missing.status_code == 404
            assert missing.json()["error_code"] == "transcript_not_found"
        unknown = _post(client, "/api/recalibrate", "missing-token")
        assert unknown.status_code == 404
        assert unknown.json()["error_code"] == "transcript_not_found"
        assert _task_count(cm) == tasks_before

def test_routes_declare_required_optional_fields(cm, monkeypatch):
    token, generation = _seed(cm)
    seen = []

    def boom(self, view_token, **kwargs):
        seen.append((kwargs.get("required_optional_fields"), kwargs.get("exact_only")))
        raise StorageReadError(retryable=True)

    monkeypatch.setattr(ViewTokenResolver, "get_cache_by_view_token_strict", boom)
    with _client(monkeypatch, cm) as client:
        for path in _ENDPOINTS:
            _assert_unavailable(_post(client, path, token), generation)
    assert seen == [
        (_DECLARED_FIELDS[path], path != "/api/edit_metadata") for path in _ENDPOINTS
    ]
    assert _task_count(cm) == 1

def test_corrupt_or_mistyped_declared_layer_fails_closed_without_writing(cm, monkeypatch):
    import video_transcript_api.cache.artifact_store as artifact_store

    token, generation = _seed(cm)
    resolver = ViewTokenResolver(cm)
    status_path = generation / "llm_status.json"
    valid_status = status_path.read_text(encoding="utf-8")

    status_path.write_text("{broken", encoding="utf-8")
    with pytest.raises(CacheGenerationCorruptError):
        resolver.get_cache_by_view_token_strict(
            token, required_optional_fields=("llm_status",), exact_only=True,
        )
    with _client(monkeypatch, cm) as client:
        _assert_unavailable(_post(client, "/api/recalibrate", token), generation)
    assert _task_count(cm) == 1

    status_path.write_text(valid_status, encoding="utf-8")
    original_load = artifact_store._load_artifact_values

    def omit_status(entries, *, include_optional_card):
        artifacts = original_load(
            entries, include_optional_card=include_optional_card
        )
        artifacts.pop("llm_status", None)
        return artifacts

    monkeypatch.setattr(artifact_store, "_load_artifact_values", omit_status)
    with pytest.raises(CacheGenerationCorruptError):
        resolver.get_cache_by_view_token_strict(
            token, required_optional_fields=("llm_status",), exact_only=True,
        )
    with _client(monkeypatch, cm) as client:
        _assert_unavailable(_post(client, "/api/recalibrate", token), generation)
    assert _task_count(cm) == 1

    def mistype_status(entries, *, include_optional_card):
        artifacts = original_load(
            entries, include_optional_card=include_optional_card
        )
        artifacts["llm_status"] = "not-an-object"
        return artifacts

    monkeypatch.setattr(artifact_store, "_load_artifact_values", mistype_status)
    with pytest.raises(CacheGenerationCorruptError):
        resolver.get_cache_by_view_token_strict(
            token, required_optional_fields=("llm_status",), exact_only=True,
        )
    with _client(monkeypatch, cm) as client:
        _assert_unavailable(_post(client, "/api/recalibrate", token), generation)
    assert _task_count(cm) == 1

    monkeypatch.undo()
    original = cm.get_cache_strict

    def mistype_return(*args, **kwargs):
        data = original(*args, **kwargs)
        if isinstance(data, dict):
            data = dict(data)
            data["llm_status"] = "not-an-object"
        return data

    monkeypatch.setattr(cm, "get_cache_strict", mistype_return)
    with pytest.raises(CacheGenerationCorruptError):
        resolver.get_cache_by_view_token_strict(
            token, required_optional_fields=("llm_status",), exact_only=True,
        )
    with _client(monkeypatch, cm) as client:
        _assert_unavailable(_post(client, "/api/recalibrate", token), generation)
    assert _task_count(cm) == 1
    monkeypatch.undo()
    assert set(resolver.get_cache_by_view_token_strict(token)) == {"task_info"}


def test_missing_declared_artifact_is_allowed(cm, monkeypatch, bound_test_runtime):
    import queue
    import video_transcript_api.api.context as context_module

    token, generation = _seed(cm)
    with cm._get_cursor() as cursor:
        cursor.execute(
            "UPDATE task_status SET status = 'success' WHERE view_token = ?",
            (token,),
        )
    (generation / "llm_status.json").unlink()
    resolver = ViewTokenResolver(cm)
    data = resolver.get_cache_by_view_token_strict(
        token, required_optional_fields=("llm_status",), exact_only=True,
    )
    assert data is not None
    assert "llm_status" not in data
    assert data["transcript_data"] == "hello transcript body"

    llm_queue = queue.Queue()
    monkeypatch.setattr(context_module, "get_llm_queue", lambda: llm_queue)
    with _client(monkeypatch, cm) as client:
        response = _post(client, "/api/recalibrate", token)
        assert response.status_code == 200, response.text
        assert response.json().get("code") == 202
        queued = llm_queue.get_nowait()
        assert queued["platform"] == "youtube"
        assert queued["media_id"] == "strict559"
        assert queued["calibrate_only"] is True


def test_missing_own_variant_ignores_corrupt_sibling(cm, monkeypatch):
    task = cm.create_task(
        url="https://www.youtube.com/watch?v=strict559sib",
        platform="youtube",
        media_id="strict559sib",
        submitted_by="owner",
        use_speaker_recognition=False,
    )
    sibling = cm.save_cache(
        platform="youtube",
        url="https://www.youtube.com/watch?v=strict559sib",
        media_id="strict559sib",
        use_speaker_recognition=True,
        transcript_data="sibling transcript",
        transcript_type="capswriter",
        title="Sibling",
    )
    (cm.cache_dir / sibling["files_loc"] / "transcript_capswriter.txt").write_bytes(b"\xff")
    before = _task_count(cm)
    with _client(monkeypatch, cm) as client:
        for path in ("/api/recalibrate", "/api/resummarize", "/api/generate_notes"):
            response = _post(client, path, task["view_token"])
            assert response.status_code == 404, response.text
            assert response.json()["error_code"] == "transcript_not_found"
    assert _task_count(cm) == before


def test_corrupt_share_card_does_not_block_write_routes(cm, monkeypatch, bound_test_runtime):
    import queue
    import video_transcript_api.api.context as context_module

    token, generation = _seed(cm)
    with cm._get_cursor() as cursor:
        cursor.execute(
            "UPDATE task_status SET status = 'success' WHERE view_token = ?",
            (token,),
        )
    (generation / "llm_share_card.json").write_text("{", encoding="utf-8")
    with pytest.raises(StorageReadError):
        ViewTokenResolver(cm).get_cache_by_view_token_strict(token)
    calls = []
    original = cm.get_cache_strict

    def spy(*args, **kwargs):
        calls.append(kwargs.get("include_optional_card"))
        return original(*args, **kwargs)

    monkeypatch.setattr(cm, "get_cache_strict", spy)
    monkeypatch.setattr(context_module, "get_llm_queue", lambda: queue.Queue())
    with _client(monkeypatch, cm) as client:
        accepted = _post(client, "/api/recalibrate", token)
        assert accepted.status_code != 503, accepted.text
        assert accepted.json()["code"] == 202
        for path in _ENDPOINTS:
            if path == "/api/recalibrate":
                continue
            response = _post(client, path, token)
            assert response.status_code != 503, response.text
            body = response.json()
            assert body.get("error_code") != "service_unavailable"
    assert calls and set(calls) == {False}
