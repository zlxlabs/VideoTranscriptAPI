"""Exercise caption rendering through the production view route and cache resolver."""

from fastapi import FastAPI
from fastapi.testclient import TestClient

from video_transcript_api.api.routes import views
from video_transcript_api.cache.cache_manager import CacheManager


def test_view_original_caption_from_cache(tmp_path, monkeypatch):
    cache = CacheManager(str(tmp_path / "cache"))
    monkeypatch.setattr(views, "cache_manager", cache)
    app = FastAPI()
    app.include_router(views.router)
    try:
        with TestClient(app) as client:
            for media_id, description in (
                ("caption-full", "First line\nSecond line <script>alert(1)</script>"),
                ("caption-empty", ""),
            ):
                url = f"https://www.youtube.com/watch?v={media_id}"
                task = cache.create_task(url=url, platform="youtube", media_id=media_id)
                cache.save_cache(
                    platform="youtube", url=url, media_id=media_id,
                    use_speaker_recognition=False, transcript_data="transcript",
                    transcript_type="capswriter", title="Sample title", author="Author",
                    description=description,
                )
                cache.update_task_status(
                    task["task_id"], "success", platform="youtube",
                    media_id=media_id, title="Sample title",
                )
                response = client.get(f"/view/{task['view_token']}")
                assert response.status_code == 200
                if description:
                    assert 'id="original-caption"' in response.text
                    assert "Second line &lt;script&gt;alert(1)&lt;/script&gt;" in response.text
                    assert "Second line <script>" not in response.text
                else:
                    assert 'id="original-caption"' not in response.text
    finally:
        cache.close()
