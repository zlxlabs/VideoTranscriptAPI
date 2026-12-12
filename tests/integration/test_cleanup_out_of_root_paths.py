"""Regression tests for #415: a historical path outside the configured storage
root must retire its database row without deleting any file, and must not
abort the rest of the cleanup sweep or the application startup.

Two cleanup entry points share one ownership rule,
`resolve_cleanup_owned_path()` in `cache/cleanup.py`:

  * `CacheManager.cleanup_expired_local_upload_receiving(temp_dir)` -- an
    expired `receiving` row whose `media_path` was recorded under a previous
    `storage.temp_dir`. This is the #415 repro: change temp_dir, restart.
  * `CacheManager.cleanup_old_cache(days)` -- a `video_cache` row whose
    `files_loc` is absolute or contains `..` and therefore lands outside
    `cache_dir`; the pre-fix code fed `self.cache_dir / Path(files_loc)`
    straight into `shutil.rmtree` with no containment check at all.

Contract locked down here:
  1. An out-of-root candidate is never deleted physically, a grep-able
     `cleanup-out-of-root-skipped` warning is logged, the database row is
     still retired, and the remaining candidates keep being processed.
  2. An out-of-root mapping that is still active (key window not closed yet)
     is neither retired nor deleted -- the original safety property survives.
  3. One failing maintenance step does not stop the later steps, and the
     failure log still names the exception type.
  4. The application still boots when such a stale row exists at startup.

Console output: English only, no emoji (project convention).
"""

import asyncio
import datetime
import importlib
import uuid
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from loguru import logger as loguru_logger

from src.video_transcript_api.cache.cache_manager import CacheManager
from src.video_transcript_api.cache.cleanup import resolve_cleanup_owned_path

# See tests/cache/test_periodic_maintenance.py for why this module is imported
# through importlib: `import ...api.app as x` would resolve to the FastAPI
# instance that api/__init__.py rebinds on the package attribute.
app_module = importlib.import_module("src.video_transcript_api.api.app")


class _StopLoop(Exception):
    """Breaks _periodic_maintenance's `while True` after exactly one pass."""


async def _raise_stop_loop(*_args, **_kwargs):
    raise _StopLoop()


@pytest.fixture
def cm(tmp_path):
    manager = CacheManager(cache_dir=str(tmp_path / "cache"))
    yield manager
    manager.close()


def _log_lines(level: str = "WARNING"):
    """Loguru sink collecting formatted lines for grep assertions."""
    lines = []

    def sink(message):
        lines.append(str(message))

    sink_id = loguru_logger.add(sink, level=level)
    return lines, sink_id


def _minimal_llm_config() -> dict:
    """Smallest llm section LLMConfig.from_dict accepts; base_url points at a
    closed local port so no code path can reach the network."""
    return {
        "api_key": "test-llm-key",
        "base_url": "http://127.0.0.1:1/v1",
        "calibrate_model": "test-calibrate-model",
        "summary_model": "test-summary-model",
    }


def _minimal_config(tmp_path: Path) -> dict:
    """Real-boot config with every writable path inside tmp_path."""
    return {
        "api": {"host": "127.0.0.1", "port": 8000, "auth_token": "test-token"},
        "concurrent": {
            "max_workers": 1,
            "queue_size": 2,
            "llm_max_workers": 1,
            "task_wallclock_seconds": 86400,
        },
        "storage": {
            "cache_dir": str(tmp_path / "cache"),
            "workspace_dir": str(tmp_path / "workspace"),
            "temp_dir": str(tmp_path / "temp"),
            "audit_db": str(tmp_path / "audit.db"),
        },
        "web": {"base_url": "http://localhost:8000"},
        "llm": _minimal_llm_config(),
        "log": {"file": str(tmp_path / "app.log")},
    }


def _receiving_intent(manager, media_path, *, key_time):
    """Register one receiving intent whose idempotency key is stamped key_time."""
    epoch_ms = int(key_time.timestamp() * 1000)
    created = datetime.datetime.fromtimestamp(epoch_ms / 1000, datetime.timezone.utc)
    intent = manager.register_local_upload(
        owner_user_id="alice",
        idempotency_key=f"{epoch_ms}-{uuid.uuid4()}",
        retention="30d",
        intent_metadata={"filename": "clip.mp4"},
        now=created + datetime.timedelta(seconds=1),
    )
    manager.set_local_upload_receiving_path(intent["upload_id"], str(media_path))
    return intent, created


def _expired_receiving_intent(manager, media_path):
    """Register one receiving intent whose 24h key window is already closed."""
    return _receiving_intent(
        manager,
        media_path,
        key_time=datetime.datetime.now(datetime.timezone.utc),
    )


def _insert_expired_cache_row(manager, files_loc, updated_at="2020-01-01 00:00:00"):
    """Insert a backdated video_cache row without touching the filesystem."""
    media_id = f"vid-{uuid.uuid4().hex[:8]}"
    with manager._get_cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO video_cache
                (platform, url, media_id, use_speaker_recognition, files_loc, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                "youtube",
                f"https://example.com/{media_id}",
                media_id,
                0,
                files_loc,
                updated_at,
            ),
        )
    return media_id


class TestReceivingCleanupOutsideTempDir:
    """#415 repro: the receiving sweep must survive a previous temp_dir."""

    def test_expired_rows_outside_temp_dir_retire_without_deleting_files(self, cm, tmp_path):
        old_temp = tmp_path / "old-temp"
        stale_source = old_temp / "task_stale" / "upload-source.bin"
        stale_source.parent.mkdir(parents=True)
        stale_source.write_bytes(b"bytes received under the previous temp_dir")

        new_temp = tmp_path / "new-temp"
        current_source = new_temp / "task_current" / "upload-source.bin"
        current_source.parent.mkdir(parents=True)
        current_source.write_bytes(b"bytes received under the current temp_dir")

        active_source = old_temp / "task_active" / "upload-source.bin"
        active_source.parent.mkdir(parents=True)
        active_source.write_bytes(b"still inside its acceptance window")

        stale_intent, created = _expired_receiving_intent(cm, stale_source)
        current_intent, _ = _expired_receiving_intent(cm, current_source)
        active_intent, _ = _receiving_intent(
            cm,
            active_source,
            key_time=created + datetime.timedelta(hours=24),
        )
        cleanup_now = created + datetime.timedelta(hours=24, seconds=2)

        lines, sink_id = _log_lines()
        try:
            retired = cm.cleanup_expired_local_upload_receiving(
                str(new_temp), now=cleanup_now
            )
        finally:
            loguru_logger.remove(sink_id)

        assert retired == 2, (
            "an out-of-root row must not abort the sweep: the in-root candidate "
            "that follows it must be retired too"
        )
        assert cm.get_local_upload_by_id(stale_intent["upload_id"]) is None, (
            "the expired row recorded under the previous temp_dir must still be retired"
        )
        assert cm.get_local_upload_by_id(current_intent["upload_id"]) is None
        active_row = cm.get_local_upload_by_id(active_intent["upload_id"])
        assert active_row is not None, "an active receiving row must never be retired"
        assert active_row["media_path"] == str(active_source)
        assert stale_source.exists(), (
            "a media path recorded under a previous temp_dir must never be deleted"
        )
        assert (
            stale_source.read_bytes() == b"bytes received under the previous temp_dir"
        )
        assert not current_source.exists(), (
            "an in-root expired receiving row must still unlink its media file"
        )
        assert active_source.exists(), (
            "an out-of-root path that is still active must not be deleted"
        )
        skipped = [line for line in lines if "cleanup-out-of-root-skipped" in line]
        assert len(skipped) == 1, (
            f"exactly one greppable skip warning for the out-of-root row, got {lines}"
        )
        assert stale_intent["upload_id"] in skipped[0]
        assert str(stale_source) in skipped[0]

    def test_prefixed_relative_media_path_unlinks_the_recorded_file(
        self, tmp_path, monkeypatch
    ):
        """media_path is cwd-relative and already contains temp_dir.

        The upload writer stores ``str(temp_dir / task / file)``. Joining that
        string onto temp_dir again looks at a doubled path, unlink misses, and
        the row is still retired.
        """
        work = tmp_path / "work"
        work.mkdir()
        monkeypatch.chdir(work)
        recorded = Path("data/temp/task_x/upload-source.bin")
        target = work / recorded
        target.parent.mkdir(parents=True)
        target.write_bytes(b"received under the relative temp_dir")

        manager = CacheManager(cache_dir=str(tmp_path / "cache"))
        try:
            intent, created = _expired_receiving_intent(manager, recorded)
            lines, sink_id = _log_lines()
            try:
                retired = manager.cleanup_expired_local_upload_receiving(
                    "data/temp",
                    now=created + datetime.timedelta(hours=24, seconds=2),
                )
            finally:
                loguru_logger.remove(sink_id)
            assert retired == 1
            assert manager.get_local_upload_by_id(intent["upload_id"]) is None
            assert not target.exists(), (
                "a media_path that already includes the relative temp_dir prefix "
                "must unlink that recorded file, not a path joined onto temp_dir again"
            )
            assert not any("cleanup-out-of-root-skipped" in line for line in lines), lines
        finally:
            manager.close()

    def test_unprefixed_relative_media_path_is_not_rebased_onto_temp_dir(
        self, tmp_path, monkeypatch
    ):
        """A cwd-relative media_path outside temp_dir must not be joined onto it."""
        work = tmp_path / "work"
        work.mkdir()
        monkeypatch.chdir(work)
        recorded = Path("task_other/upload-source.bin")
        recorded_file = work / recorded
        recorded_file.parent.mkdir(parents=True)
        recorded_file.write_bytes(b"recorded outside temp_dir")
        other_task = work / "data" / "temp" / "task_other" / "upload-source.bin"
        other_task.parent.mkdir(parents=True)
        other_task.write_bytes(b"another task still inside temp_dir")

        manager = CacheManager(cache_dir=str(tmp_path / "cache"))
        try:
            intent, created = _expired_receiving_intent(manager, recorded)
            lines, sink_id = _log_lines()
            try:
                retired = manager.cleanup_expired_local_upload_receiving(
                    "data/temp",
                    now=created + datetime.timedelta(hours=24, seconds=2),
                )
            finally:
                loguru_logger.remove(sink_id)
            assert retired == 1
            assert manager.get_local_upload_by_id(intent["upload_id"]) is None
            assert other_task.read_bytes() == b"another task still inside temp_dir", (
                "a relative media_path outside temp_dir must not be joined onto "
                "temp_dir and unlinked"
            )
            assert recorded_file.exists(), (
                "an out-of-root relative media_path must not be deleted"
            )
            skipped = [line for line in lines if "cleanup-out-of-root-skipped" in line]
            assert skipped, lines
        finally:
            manager.close()

    def test_path_changed_between_snapshot_and_retire_is_not_deleted(
        self, tmp_path
    ):
        """A path committed after the snapshot is not the path that gets unlinked."""
        import sqlite3

        old_file = tmp_path / "old-upload.bin"
        new_file = tmp_path / "new-upload.bin"
        old_file.write_bytes(b"snapshot path, already reused")
        new_file.write_bytes(b"path written before the row was retired")
        manager = CacheManager(
            cache_dir=str(tmp_path / "cache"), db_path=str(tmp_path / "cache.db")
        )
        try:
            intent, created = _expired_receiving_intent(manager, old_file)
            upload_id = intent["upload_id"]
            rewrote = {"done": False}
            real_timestamp = manager._upload_key_timestamp

            def timestamp_then_rewrite(idempotency_key):
                if not rewrote["done"]:
                    rewrote["done"] = True
                    other = sqlite3.connect(manager.db_path)
                    try:
                        other.execute(
                            "UPDATE local_uploads SET media_path = ? "
                            "WHERE upload_id = ?",
                            (str(new_file), upload_id),
                        )
                        other.commit()
                    finally:
                        other.close()
                return real_timestamp(idempotency_key)

            manager._upload_key_timestamp = timestamp_then_rewrite
            retired = manager.cleanup_expired_local_upload_receiving(
                str(tmp_path),
                now=created + datetime.timedelta(hours=24, seconds=2),
            )
            assert rewrote["done"]
            assert retired == 0, "a path that changed must not be retired this pass"
            assert old_file.read_bytes() == b"snapshot path, already reused"
            assert new_file.read_bytes() == b"path written before the row was retired"
            kept = manager.get_local_upload_by_id(upload_id)
            assert kept is not None
            assert kept["media_path"] == str(new_file)
        finally:
            manager.close()


class TestCacheCleanupOutsideCacheDir:
    """`video_cache.files_loc` must never reach rmtree when it escapes cache_dir."""

    def test_absolute_files_loc_outside_cache_dir_retires_row_only(self, cm, tmp_path):
        outside_dir = tmp_path / "outside" / "media"
        outside_dir.mkdir(parents=True)
        artifact = outside_dir / "transcript_funasr.json"
        artifact.write_text("{}", encoding="utf-8")
        media_id = _insert_expired_cache_row(cm, str(outside_dir))

        lines, sink_id = _log_lines()
        try:
            deleted = cm.cleanup_old_cache(days=1)
        finally:
            loguru_logger.remove(sink_id)

        assert deleted == 1, "the row must still be retired for the sweep to converge"
        assert cm.get_cache("youtube", media_id) is None
        assert outside_dir.exists(), (
            "an absolute files_loc outside cache_dir must never be rmtree'd"
        )
        assert artifact.exists()
        skipped = [line for line in lines if "cleanup-out-of-root-skipped" in line]
        assert skipped, f"expected a greppable skip warning, got {lines}"
        assert media_id in skipped[0]

    def test_traversing_files_loc_outside_cache_dir_retires_row_only(self, cm, tmp_path):
        outside_dir = tmp_path / "outside" / "media"
        outside_dir.mkdir(parents=True)
        artifact = outside_dir / "llm_summary.txt"
        artifact.write_text("summary", encoding="utf-8")
        media_id = _insert_expired_cache_row(cm, "../outside/media")

        lines, sink_id = _log_lines()
        try:
            deleted = cm.cleanup_old_cache(days=1)
        finally:
            loguru_logger.remove(sink_id)

        assert deleted == 1
        assert cm.get_cache("youtube", media_id) is None
        assert artifact.exists(), (
            "a files_loc containing '..' that escapes cache_dir must never be rmtree'd"
        )
        skipped = [line for line in lines if "cleanup-out-of-root-skipped" in line]
        assert skipped, f"expected a greppable skip warning, got {lines}"

    @pytest.mark.parametrize(
        "files_loc_kind",
        ["empty", "dot", "dot_slash", "absolute_root"],
    )
    def test_files_loc_covering_cache_root_retires_row_without_rmtree(
        self, tmp_path, files_loc_kind
    ):
        """'.' / '' / the root path itself must not rmtree the cache root."""
        cache_dir = tmp_path / "cache"
        manager = CacheManager(
            cache_dir=str(cache_dir), db_path=str(tmp_path / "cache.db")
        )
        try:
            keeper = cache_dir / "still-valid" / "transcript.txt"
            keeper.parent.mkdir(parents=True)
            keeper.write_text("keep", encoding="utf-8")
            files_loc = {
                "empty": "",
                "dot": ".",
                "dot_slash": "./",
                "absolute_root": str(cache_dir),
            }[files_loc_kind]
            media_id = _insert_expired_cache_row(manager, files_loc)
            lines, sink_id = _log_lines()
            try:
                deleted = manager.cleanup_old_cache(days=1)
            finally:
                loguru_logger.remove(sink_id)
            assert keeper.read_text(encoding="utf-8") == "keep", (
                f"files_loc={files_loc!r} must not rmtree the cache root"
            )
            assert deleted == 1
            assert manager.get_cache("youtube", media_id) is None
            skipped = [line for line in lines if "cleanup-out-of-root-skipped" in line]
            assert skipped, f"expected a greppable skip warning, got {lines}"
        finally:
            manager.close()


class TestCleanupOwnershipRule:
    """The shared rule both cleanup entry points now resolve candidates through."""

    def test_rule_returns_recorded_location_inside_root_and_none_outside(self, tmp_path):
        from src.video_transcript_api.cache.cleanup import resolve_cleanup_owned_path

        root = tmp_path / "cache"
        root.mkdir()
        inside = root / "youtube" / "2026" / "vid-1"

        assert resolve_cleanup_owned_path(root, "youtube/2026/vid-1") == inside
        assert resolve_cleanup_owned_path(root, str(inside)) == inside

        assert resolve_cleanup_owned_path(root, "../outside/media") is None
        assert resolve_cleanup_owned_path(root, str(tmp_path / "outside")) is None

    def test_prefixed_relative_path_stays_cwd_relative(self, tmp_path, monkeypatch):
        work = tmp_path / "work"
        work.mkdir()
        monkeypatch.chdir(work)
        recorded = Path("data/temp/task/upload.bin")
        assert resolve_cleanup_owned_path(
            "data/temp", recorded, relative_to_root=False
        ) == recorded

    def test_unprefixed_relative_media_path_is_not_rebased(
        self, tmp_path, monkeypatch
    ):
        work = tmp_path / "work"
        work.mkdir()
        monkeypatch.chdir(work)
        assert resolve_cleanup_owned_path(
            "data/temp", "task_other/upload-source.bin", relative_to_root=False
        ) is None

    def test_cache_root_itself_is_not_an_owned_cleanup_target(self, tmp_path):
        root = tmp_path / "cache"
        root.mkdir()
        assert resolve_cleanup_owned_path(root, "") is None
        assert resolve_cleanup_owned_path(root, ".") is None
        assert resolve_cleanup_owned_path(root, "./") is None
        assert resolve_cleanup_owned_path(root, str(root)) is None


class TestMaintenanceStepIsolation:
    """One failing step must not stop the later steps of the same sweep."""

    def test_failing_receiving_cleanup_does_not_block_later_cleanup_steps(
        self, monkeypatch
    ):
        cache_manager = MagicMock(name="cache_manager")
        cache_manager.cleanup_old_cache.return_value = 3
        cache_manager.cleanup_task_status.return_value = 0
        cache_manager.reconcile_runtime_orphaned_tasks.return_value = 0
        cache_manager.cleanup_expired_local_upload_receiving.side_effect = ValueError(
            "simulated out-of-root receiving path"
        )
        audit_logger = MagicMock(name="audit_logger")
        audit_logger.cleanup_old_logs.return_value = 0
        runtime = MagicMock(name="runtime")
        runtime.inflight_registry.all_task_ids.return_value = set()

        async def _run(func, *args, **kwargs):
            return func(*args, **kwargs)

        runtime.run_maintenance.side_effect = _run
        runtime.recovery_pending = False
        logger_double = MagicMock(name="logger")

        monkeypatch.setattr(app_module, "get_cache_manager", lambda: cache_manager)
        monkeypatch.setattr(app_module, "get_audit_logger", lambda: audit_logger)
        monkeypatch.setattr(app_module, "get_logger", lambda: logger_double)
        monkeypatch.setattr(app_module, "get_runtime", lambda: runtime)
        monkeypatch.setattr(app_module.asyncio, "sleep", _raise_stop_loop)

        config = {
            "concurrent": {"task_wallclock_seconds": 86400},
            "storage": {
                "cache_retention_days": 30,
                "task_status_retention_days": 180,
                "audit_log_retention_days": 90,
            },
        }
        with pytest.raises(_StopLoop):
            asyncio.run(app_module._periodic_maintenance(config))

        cache_manager.cleanup_old_cache.assert_called_once()
        cache_manager.cleanup_task_status.assert_called_once()
        audit_logger.cleanup_old_logs.assert_called_once()
        logged = " ".join(str(call.args[0]) for call in logger_double.exception.call_args_list)
        assert "ValueError" in logged, (
            "a skipped step must keep the exception type in its log line, got: "
            f"{logger_double.exception.call_args_list}"
        )
        assert "cleanup_expired_local_upload_receiving" in logged

    def test_snapshot_repair_failure_skips_status_cleanup(
        self, monkeypatch
    ):
        """A failed snapshot repair must not be followed by task-status deletion."""
        cache_manager = MagicMock(name="cache_manager")
        cache_manager.cleanup_old_cache.return_value = 3
        cache_manager.cleanup_task_status.return_value = 4
        cache_manager.reconcile_runtime_orphaned_tasks.return_value = 0
        cache_manager.cleanup_expired_local_upload_receiving.return_value = 0
        audit_logger = MagicMock(name="audit_logger")
        audit_logger.repair_task_snapshots.side_effect = RuntimeError(
            "snapshot archive unavailable"
        )
        audit_logger.cleanup_old_logs.return_value = 2
        runtime = MagicMock(name="runtime")
        runtime.inflight_registry.all_task_ids.return_value = set()

        async def _run(func, *args, **kwargs):
            return func(*args, **kwargs)

        runtime.run_maintenance.side_effect = _run
        runtime.recovery_pending = False
        logger_double = MagicMock(name="logger")

        monkeypatch.setattr(app_module, "get_cache_manager", lambda: cache_manager)
        monkeypatch.setattr(app_module, "get_audit_logger", lambda: audit_logger)
        monkeypatch.setattr(app_module, "get_logger", lambda: logger_double)
        monkeypatch.setattr(app_module, "get_runtime", lambda: runtime)
        monkeypatch.setattr(app_module.asyncio, "sleep", _raise_stop_loop)

        config = {
            "concurrent": {"task_wallclock_seconds": 86400},
            "storage": {
                "cache_retention_days": 30,
                "task_status_retention_days": 180,
                "audit_log_retention_days": 90,
                "temp_dir": "/tmp/unused-temp",
            },
        }
        with pytest.raises(_StopLoop):
            asyncio.run(app_module._periodic_maintenance(config))

        cache_manager.cleanup_expired_local_upload_receiving.assert_called_once()
        cache_manager.cleanup_old_cache.assert_called_once()
        audit_logger.cleanup_old_logs.assert_called_once()
        cache_manager.cleanup_task_status.assert_not_called()
        warnings = " ".join(
            " ".join(str(arg) for arg in call.args)
            for call in logger_double.warning.call_args_list
        )
        assert "snapshot-repair-failed-skip-status-cleanup" in warnings
        logged = " ".join(
            str(call.args[0]) for call in logger_double.exception.call_args_list
        )
        assert "RuntimeError" in logged


class TestStartupWithStaleReceivingRow:
    """The lifespan must survive the historical row that used to abort boot."""

    def test_app_boots_with_expired_receiving_row_from_previous_temp_dir(
        self, tmp_path, monkeypatch
    ):
        from src.video_transcript_api.utils.notifications import init_all_notifiers

        config = _minimal_config(tmp_path)
        cache_dir = config["storage"]["cache_dir"]
        old_temp = tmp_path / "old-temp"
        stale_source = old_temp / "task_stale" / "upload-source.bin"
        stale_source.parent.mkdir(parents=True)
        stale_source.write_bytes(b"survived the temp_dir change")

        seed_manager = CacheManager(cache_dir=cache_dir)
        epoch_ms = int(
            (
                datetime.datetime.now(datetime.timezone.utc)
                - datetime.timedelta(hours=25)
            ).timestamp()
            * 1000
        )
        upload_id = f"upload_{uuid.uuid4().hex}"
        with seed_manager._get_cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO local_uploads
                    (upload_id, owner_user_id, idempotency_key,
                     idempotency_created_at, metadata_fingerprint, state,
                     retention, created_at, media_path)
                VALUES (?, 'alice', ?, ?, 'seed', 'receiving', '30d', ?, ?)
                """,
                (
                    upload_id,
                    f"{epoch_ms}-{uuid.uuid4()}",
                    datetime.datetime.now(datetime.timezone.utc).strftime(
                        "%Y-%m-%d %H:%M:%S"
                    ),
                    datetime.datetime.now(datetime.timezone.utc).strftime(
                        "%Y-%m-%d %H:%M:%S"
                    ),
                    str(stale_source),
                ),
            )
        seed_manager.close()

        app = app_module.create_app(config_loader=lambda: config)
        try:
            with TestClient(app) as client:
                assert client.get("/livez").status_code == 200, (
                    "startup must not abort on an out-of-root receiving row"
                )
                check_manager = CacheManager(cache_dir=cache_dir)
                try:
                    assert check_manager.get_local_upload_by_id(upload_id) is None, (
                        "the stale row must be retired during startup"
                    )
                finally:
                    check_manager.close()
        finally:
            init_all_notifiers()

        assert stale_source.exists(), (
            "the file recorded under the previous temp_dir must survive startup"
        )
        assert stale_source.read_bytes() == b"survived the temp_dir change"
