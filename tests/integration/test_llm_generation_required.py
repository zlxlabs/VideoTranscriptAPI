"""Generation contract across the real route, queue, worker and cache files."""
import queue
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from video_transcript_api.api import context
from video_transcript_api.api.routes import tasks
from video_transcript_api.api.services import llm_ops
from video_transcript_api.cache.cache_manager import CacheGenerationMismatch, CacheManager
from video_transcript_api.llm.processors.notes_processor import compute_notes_anchor_fingerprint

PLATFORM, MEDIA_ID, URL = "generic", "generation-test", "https://example.com/generation"
ROUTES = ("recalibrate", "resummarize", "generate_notes")
SEGMENTS = [{"start_time": 0, "end_time": 60, "speaker": "Host", "text": "transcript A"}]


@pytest.fixture
def cache(tmp_path):
    manager = CacheManager(str(tmp_path / "cache"))
    yield manager
    manager.close()


def publish(cache, content, variant=False):
    return cache.save_cache(PLATFORM, URL, MEDIA_ID, variant, content, "capswriter", title="Demo")["files_loc"]


@pytest.fixture
def producer(cache, monkeypatch):
    user = {"user_id": "owner", "api_key": "test", "is_legacy": True}
    task = cache.create_task(URL, platform=PLATFORM, media_id=MEDIA_ID, submitted_by=user["user_id"])
    assert cache.update_task_status(task["task_id"], "success", suppress_terminal_notification=True)
    llm_queue = queue.Queue()
    monkeypatch.setattr(context, "get_llm_queue", lambda: llm_queue)
    from video_transcript_api.api.context import _InflightTaskRegistry

    monkeypatch.setattr(
        context,
        "get_inflight_registry",
        lambda: _InflightTaskRegistry({"transcription": 4, "llm": 4}),
    )
    monkeypatch.setattr(tasks, "cache_manager", cache)
    monkeypatch.setattr(tasks, "user_manager", MagicMock())
    monkeypatch.setattr(tasks, "audit_logger", MagicMock())
    app = FastAPI()
    app.include_router(tasks.router)
    app.dependency_overrides[tasks.verify_token] = lambda: user
    with TestClient(app) as client:
        yield lambda route: client.post(f"/api/{route}", json={"view_token": task["view_token"]}), llm_queue


def seed_chapters(cache, generation, variant):
    fingerprint = compute_notes_anchor_fingerprint(SEGMENTS)
    cache.save_llm_result(PLATFORM, MEDIA_ID, variant, "structured", {"dialogs": SEGMENTS}, expected_files_loc=generation)
    cache.save_llm_result(
        PLATFORM, MEDIA_ID, variant, "chapters",
        {"chapters": [{"title": "Chapter"}], "source": {"kind": "dialogs", "fingerprint": fingerprint}},
        expected_files_loc=generation,
    )
    cache.save_llm_status(PLATFORM, MEDIA_ID, variant, chapters_status="generated", expected_files_loc=generation)
    return fingerprint


def install_exact_read_republish_hook(cache, generation_a, monkeypatch):
    """After the resolver's exact-variant read, synchronously publish a newer generation."""
    state = {"fired": False, "generation_b": None}

    def wrap(original):
        def hooked(*args, **kwargs):
            result = original(*args, **kwargs)
            if (
                not state["fired"]
                and kwargs.get("exact_variant") is True
                and kwargs.get("platform") == PLATFORM
                and kwargs.get("media_id") == MEDIA_ID
                and not kwargs.get("use_speaker_recognition")
                and result is not None
                and result.get("lineage") == generation_a
            ):
                state["generation_b"] = publish(cache, "transcript B")
                state["fired"] = True
            return result

        return hooked

    for name in ("get_cache", "get_cache_strict"):
        monkeypatch.setattr(cache, name, wrap(getattr(cache, name)))
    return state


@pytest.mark.parametrize("route", ROUTES)
def test_enqueue_payload_pins_generation_after_exact_read_race(cache, producer, monkeypatch, route):
    post, llm_queue = producer
    generation_a = publish(cache, "transcript A")
    if route == "generate_notes":
        seed_chapters(cache, generation_a, False)
    race = install_exact_read_republish_hook(cache, generation_a, monkeypatch)

    response = post(route)
    assert race["fired"] and race["generation_b"] != generation_a

    current = cache.get_cache(
        PLATFORM, MEDIA_ID, use_speaker_recognition=False, exact_variant=True,
    )
    assert current["files_loc"] == race["generation_b"]
    assert current["transcript_data"] == "transcript B"

    if route in ("resummarize", "generate_notes"):
        assert response.status_code == 500
        assert "CACHE-GENERATION-MISMATCH" in response.json()["detail"]
        assert llm_queue.empty()
    else:
        assert response.status_code == 200 and response.json()["code"] == 202
        payload = llm_queue.get_nowait()
        assert payload["expected_files_loc"] == generation_a
        assert payload["transcript"] == "transcript A"


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("replace", (False, True))
def test_real_payload_and_worker_generation(cache, producer, monkeypatch, route, replace):
    post, llm_queue = producer
    # A sibling exists, but the producer must use the original task's exact plain variant.
    publish(cache, "speaker variant", variant=True)
    generation = publish(cache, "transcript A")
    fingerprint = seed_chapters(cache, generation, False) if route == "generate_notes" else None
    response = post(route)
    assert response.status_code == 200 and response.json()["code"] == 202
    payload = llm_queue.get_nowait()
    assert payload["task_id"] == response.json()["data"]["task_id"]
    assert payload["expected_files_loc"] == generation == cache.get_cache(
        PLATFORM, MEDIA_ID, use_speaker_recognition=False, exact_variant=True,
    )["lineage"]
    assert payload["transcript"] == "transcript A"

    def process(*, content, **_):
        assert content == "transcript A"
        return {"calibrated_text": "calibrated A", "summary_text": "summary A",
                "stats": {"calibration_status": "full", "summary_status": "generated"}}

    notes = MagicMock()
    notes.process.return_value = SimpleNamespace(status="generated", text="notes A", fingerprint=fingerprint, chapter_count=1)
    notes.process.side_effect = RuntimeError("old notes processor failed") if replace else None
    monkeypatch.setattr(llm_ops, "NotesProcessor", lambda **_: notes)
    monkeypatch.setattr(llm_ops, "cache_manager", cache)
    monkeypatch.setattr(llm_ops, "llm_task_queue", llm_queue)
    router = MagicMock()
    monkeypatch.setattr(llm_ops, "get_notification_router", lambda: router)
    monkeypatch.setattr(llm_ops, "llm_coordinator", SimpleNamespace(process=process, llm_client=MagicMock(), config=SimpleNamespace(get_models=dict)))

    if replace:
        replacement = publish(cache, "transcript B")
        cache.save_llm_result(PLATFORM, MEDIA_ID, False, "summary", "summary B", expected_files_loc=replacement)
        cache.save_llm_status(PLATFORM, MEDIA_ID, False, summary_status="generated", expected_files_loc=replacement)
        active = cache.get_cache(PLATFORM, MEDIA_ID, exact_variant=True)
        assert active["lineage"] == replacement
        directory = Path(active["file_path"])
        before = disk_bytes(directory)
        assert before["llm_summary.txt"] == b"summary B"
        assert "llm_status.json" in before

    llm_ops._handle_llm_task(payload)

    terminal = cache.get_task_by_id(payload["task_id"])
    assert llm_queue.unfinished_tasks == 0
    if replace:
        assert terminal["status"] == "failed"
        assert "superseded" in terminal["error_message"]
        assert "superseded" in router.notify_task_status.call_args.kwargs["error"]
        assert cache.get_cache(PLATFORM, MEDIA_ID, exact_variant=True)["file_path"] == str(directory)
        assert disk_bytes(directory) == before
    else:
        assert terminal["status"] == "success"
        artifact, content = {
            "recalibrate": ("llm_calibrated.txt", "calibrated A"),
            "resummarize": ("llm_summary.txt", "summary A"),
            "generate_notes": ("llm_notes.txt", "notes A"),
        }[route]
        active = cache.get_cache(PLATFORM, MEDIA_ID, exact_variant=True)
        assert active["lineage"] == generation and active["files_loc"] != generation
        assert (Path(active["file_path"]) / artifact).read_bytes() == content.encode()


def disk_bytes(directory: Path):
    return {file.name: file.read_bytes() for file in directory.iterdir() if file.is_file()}


@pytest.mark.parametrize("route", ROUTES)
def test_route_refuses_legacy_sibling_only_read(cache, producer, route):
    post, llm_queue = producer
    generation = publish(cache, "speaker variant", variant=True)
    seed_chapters(cache, generation, True)
    assert post(route).status_code == 404
    assert llm_queue.empty()


@pytest.mark.parametrize("method,fields", [
    ("save_llm_result", {"llm_type": "notes", "content": "old notes"}),
    ("save_llm_status", {"notes_status": "failed"}),
    ("stage_llm_publication", {}),
])
def test_llm_writes_require_generation_and_reject_stale(cache, method, fields):
    old = publish(cache, "transcript A")
    new = publish(cache, "transcript B")
    cache.save_llm_result(PLATFORM, MEDIA_ID, False, "notes", "notes B", expected_files_loc=new)
    directory = Path(cache.get_cache(PLATFORM, MEDIA_ID, exact_variant=True)["file_path"])
    before = disk_bytes(directory)

    def write(*args, **kwargs):
        publication = getattr(cache, method)(*args, **kwargs)
        if method == "stage_llm_publication":
            with publication as staged:
                cache.write_llm_artifact(staged, "notes", "stale notes")

    with pytest.raises(TypeError, match="expected_files_loc"):
        write(PLATFORM, MEDIA_ID, False, **fields)
    for missing in (None, ""):
        with pytest.raises(CacheGenerationMismatch, match=f"CACHE-GENERATION-REQUIRED.*{method}"):
            write(PLATFORM, MEDIA_ID, False, expected_files_loc=missing, **fields)
    with pytest.raises(CacheGenerationMismatch, match="CACHE-GENERATION-MISMATCH.*superseded"):
        write(PLATFORM, MEDIA_ID, False, expected_files_loc=old, **fields)
    assert cache.get_cache(PLATFORM, MEDIA_ID, exact_variant=True)["file_path"] == str(directory)
    assert disk_bytes(directory) == before
