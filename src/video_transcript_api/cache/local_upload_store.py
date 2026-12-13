"""Local-upload persistence for :class:`CacheManager`."""

import datetime
import hashlib
import json
import secrets
import uuid
from typing import Any, Callable, Dict, Optional

from ..utils.logging import setup_logger
from .cleanup import CLEANUP_OUT_OF_ROOT_SKIPPED, resolve_cleanup_owned_path

logger = setup_logger("cache_manager")


class _LocalUploadStoreMixin:

    _UPLOAD_IDEMPOTENCY_WINDOW = datetime.timedelta(hours=24)

    _UPLOAD_KEY_FUTURE_SKEW = datetime.timedelta(minutes=5)

    @staticmethod
    def _upload_key_timestamp(idempotency_key: str) -> datetime.datetime:
        """Parse the producer key `<UTC epoch ms>-<UUID>` without accepting aliases."""
        if not isinstance(idempotency_key, str) or "-" not in idempotency_key:
            raise ValueError("idempotency key must be <UTC_epoch_ms>-<UUID>")
        epoch_text, uuid_text = idempotency_key.split("-", 1)
        if len(epoch_text) != 13 or not epoch_text.isascii() or not epoch_text.isdigit():
            raise ValueError("idempotency key must be <UTC_epoch_ms>-<UUID>")
        try:
            parsed_uuid = uuid.UUID(uuid_text)
        except ValueError as exc:
            raise ValueError("idempotency key must be <UTC_epoch_ms>-<UUID>") from exc
        if str(parsed_uuid) != uuid_text.lower():
            raise ValueError("idempotency key must use canonical UUID text")
        return datetime.datetime.fromtimestamp(
            int(epoch_text) / 1000, tz=datetime.timezone.utc
        )

    @classmethod
    def _validate_upload_key_window(
        cls, idempotency_key: str, now: datetime.datetime
    ) -> datetime.datetime:
        created_at = cls._upload_key_timestamp(idempotency_key)
        if now.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        now = now.astimezone(datetime.timezone.utc)
        if created_at > now + cls._UPLOAD_KEY_FUTURE_SKEW:
            raise ValueError("idempotency key exceeds allowed clock skew")
        if now - created_at >= cls._UPLOAD_IDEMPOTENCY_WINDOW:
            raise ValueError("idempotency key is outside the 24-hour acceptance window")
        return created_at

    @staticmethod
    def _utc_sql_timestamp(value: datetime.datetime) -> str:
        if value.tzinfo is None:
            raise ValueError("timestamp must be timezone-aware")
        return value.astimezone(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    def register_local_upload(
        self,
        *,
        owner_user_id: str,
        idempotency_key: str,
        retention: str,
        intent_metadata: Optional[Dict[str, Any]] = None,
        now: Optional[datetime.datetime] = None,
    ) -> Dict[str, Any]:
        """Persist one owner's upload intent in cache.db; this does not receive media."""
        if not isinstance(owner_user_id, str) or not owner_user_id.strip():
            raise ValueError("owner_user_id must be non-empty")
        if retention not in {"30d", "never"}:
            raise ValueError("retention must be '30d' or 'never'")
        canonical_metadata = json.dumps(
            {"retention": retention, "metadata": intent_metadata or {}},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        metadata_fingerprint = hashlib.sha256(canonical_metadata.encode("utf-8")).hexdigest()
        now = now or datetime.datetime.now(datetime.timezone.utc)
        with self._get_cursor() as cursor:
            cursor.execute("BEGIN IMMEDIATE")
            cursor.execute(
                "SELECT * FROM local_uploads WHERE owner_user_id = ? AND idempotency_key = ?",
                (owner_user_id, idempotency_key),
            )
            existing = cursor.fetchone()
            if existing is not None:
                record = dict(existing)
                if record["metadata_fingerprint"] != metadata_fingerprint:
                    raise ValueError("idempotency key metadata conflicts with recorded intent")
                record["_created"] = False
                return record
            created_at = self._validate_upload_key_window(idempotency_key, now)
            upload_id = f"upload_{uuid.uuid4().hex}"
            cursor.execute(
                """INSERT INTO local_uploads
                   (upload_id, owner_user_id, idempotency_key, idempotency_created_at,
                    metadata_fingerprint, state, retention, created_at)
                   VALUES (?, ?, ?, ?, ?, 'receiving', ?, ?)""",
                (
                    upload_id,
                    owner_user_id,
                    idempotency_key,
                    self._utc_sql_timestamp(created_at),
                    metadata_fingerprint,
                    retention,
                    self._utc_sql_timestamp(now),
                ),
            )
            cursor.execute("SELECT * FROM local_uploads WHERE upload_id = ?", (upload_id,))
            record = dict(cursor.fetchone())
            record["_created"] = True
            return record

    def set_local_upload_receiving_path(self, upload_id: str, media_path: str) -> None:
        with self._get_cursor() as cursor:
            cursor.execute(
                """UPDATE local_uploads SET media_path = ?
                   WHERE upload_id = ? AND state = 'receiving' AND root_task_id IS NULL""",
                (media_path, upload_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("local upload is not in receiving state")

    def cleanup_expired_local_upload_receiving(
        self, temp_dir: str, *, now: Optional[datetime.datetime] = None
    ) -> int:
        """Retire receiving-only idempotency records after their key window."""
        now = now or datetime.datetime.now(datetime.timezone.utc)
        if now.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        now = now.astimezone(datetime.timezone.utc)
        with self._get_cursor() as cursor:
            cursor.execute(
                """SELECT upload_id, idempotency_key, media_path
                   FROM local_uploads WHERE state = 'receiving'"""
            )
            candidates = [dict(row) for row in cursor.fetchall()]

        expired = [
            row for row in candidates
            if now >= self._upload_key_timestamp(row["idempotency_key"])
            + self._UPLOAD_IDEMPOTENCY_WINDOW
        ]
        # #415: a row recorded under a previous storage.temp_dir must not abort
        # the sweep. media_path is the path the upload writer recorded (absolute,
        # or relative to the process cwd and already containing the temp-dir
        # prefix), so ownership is judged against that recorded path, not by
        # joining it onto temp_dir a second time.
        deleted = 0
        for row in expired:
            retired_path = None
            owned_path = None
            with self._get_cursor() as cursor:
                cursor.execute("BEGIN IMMEDIATE")
                cursor.execute(
                    """SELECT state, idempotency_key, media_path FROM local_uploads
                       WHERE upload_id = ?""",
                    (row["upload_id"],),
                )
                current = cursor.fetchone()
                if (
                    current is not None
                    and current["state"] == "receiving"
                    and current["media_path"] == row["media_path"]
                    and now >= self._upload_key_timestamp(current["idempotency_key"])
                    + self._UPLOAD_IDEMPOTENCY_WINDOW
                ):
                    # Same read as the DELETE: a path that changed after the
                    # snapshot fails the equality check and is left untouched.
                    retired_path = current["media_path"]
                    if retired_path:
                        owned_path = resolve_cleanup_owned_path(
                            temp_dir, retired_path, relative_to_root=False
                        )
                        if (
                            owned_path is not None
                            and owned_path.exists()
                            and not owned_path.is_file()
                        ):
                            raise ValueError(
                                "receiving upload media mapping is not a file"
                            )
                    cursor.execute(
                        "DELETE FROM local_uploads WHERE upload_id = ? AND state = 'receiving'",
                        (row["upload_id"],),
                    )
                    if cursor.rowcount != 1:
                        retired_path = None
                        owned_path = None
                    else:
                        deleted += 1
            if not retired_path:
                continue
            if owned_path is None:
                logger.warning(
                    f"{CLEANUP_OUT_OF_ROOT_SKIPPED}: expired receiving upload "
                    f"{row['upload_id']} points outside {temp_dir}: "
                    f"{retired_path}; retiring the row without deleting files"
                )
                continue
            owned_path.unlink(missing_ok=True)
        return deleted

    def accept_local_upload(
        self,
        upload_id: str,
        *,
        media_id: str,
        title: Optional[str] = None,
        processing_options: Optional[Dict[str, Any]] = None,
        task_id: Optional[str] = None,
        filename: Optional[str] = None,
        source_url: Optional[str] = None,
        request_metadata: Optional[Dict[str, Any]] = None,
        media_path: Optional[str] = None,
        byte_size: Optional[int] = None,
        sha256: Optional[str] = None,
        notification_webhooks: Optional[Dict[str, Any]] = None,
        notify_targets: Optional[Dict[str, str]] = None,
        enqueue: Optional[Callable[[Dict[str, Any]], None]] = None,
        now: Optional[datetime.datetime] = None,
    ) -> Dict[str, Any]:
        """Create root/admission and optionally hand off once before SQL commit.

        The HTTP producer must supply its queue's synchronous ``put_nowait`` callback;
        it executes inside this no-await SQL transaction and the payload embeds
        ``notification_webhooks`` verbatim. If commit fails after the callback
        succeeds, the dispatcher rejects the stale item against durable state.
        """
        if not media_id:
            raise ValueError("media_id must be non-empty")
        now = now or datetime.datetime.now(datetime.timezone.utc)
        task_id = task_id or self.generate_task_id()
        view_token = f"upload_{secrets.token_urlsafe(32)}"
        options_json = json.dumps(processing_options or {}, ensure_ascii=False, sort_keys=True)
        effective_notify_targets = (
            notify_targets if notify_targets is not None
            else notification_webhooks or {}
        )
        with self._get_cursor() as cursor:
            cursor.execute("BEGIN IMMEDIATE")
            cursor.execute("SELECT * FROM local_uploads WHERE upload_id = ?", (upload_id,))
            upload = cursor.fetchone()
            if upload is None:
                raise ValueError("local upload intent does not exist")
            if upload["state"] == "accepted":
                return dict(upload)
            if upload["revoked_at"] is not None:
                raise ValueError("revoked local upload cannot be accepted")
            self._validate_upload_key_window(upload["idempotency_key"], now)
            cursor.execute(
                """INSERT INTO task_status
                   (task_id, view_token, url, platform, media_id, status, title,
                    processing_options, submitted_by, notify_targets)
                   VALUES (?, '', ?, 'local_upload', ?, 'queued', ?, ?, ?, ?)""",
                (
                    task_id, source_url or "", media_id, title, options_json,
                    upload["owner_user_id"],
                    json.dumps(effective_notify_targets, sort_keys=True),
                ),
            )
            cursor.execute(
                """UPDATE local_uploads
                   SET state = 'accepted', root_task_id = ?, media_id = ?, view_token = ?,
                       filename = ?, source_url = ?, request_metadata = ?, media_path = ?,
                       byte_size = ?, sha256 = ?
                   WHERE upload_id = ? AND state = 'receiving' AND revoked_at IS NULL""",
                (
                    task_id, media_id, view_token, filename, source_url,
                    json.dumps(request_metadata or {}, ensure_ascii=False, sort_keys=True),
                    media_path, byte_size, sha256, upload_id,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("local upload acceptance lost its receiving state")
            cursor.execute("SELECT * FROM local_uploads WHERE upload_id = ?", (upload_id,))
            record = dict(cursor.fetchone())
            if enqueue is not None:
                enqueue({
                    "id": task_id,
                    "url": source_url or "",
                    "platform": "local_upload",
                    "processing_options": json.loads(options_json),
                    "notification_webhooks": dict(effective_notify_targets),
                })
            return record

    def get_admitted_local_upload_by_task(
        self, task_id: str
    ) -> Optional[Dict[str, Any]]:
        """Return only a queued root backed by a durable accepted upload mapping."""
        with self._get_cursor() as cursor:
            cursor.execute(
                """SELECT u.* FROM local_uploads u
                   JOIN task_status t ON t.task_id = u.root_task_id
                   WHERE u.root_task_id = ? AND u.state = 'accepted'
                     AND u.error_code IS NULL AND t.task_id = u.root_task_id
                     AND t.platform = 'local_upload' AND t.media_id = u.media_id
                     AND t.submitted_by = u.owner_user_id AND t.view_token = ''
                     AND t.status = 'queued'""",
                (task_id,),
            )
            row = cursor.fetchone()
            return dict(row) if row is not None else None

    def get_local_upload_for_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        """Resolve delivery metadata by this task's isolated upload media identity."""
        with self._get_cursor() as cursor:
            cursor.execute(
                """SELECT u.* FROM local_uploads u
                   JOIN task_status t ON t.platform = 'local_upload'
                     AND t.media_id = u.media_id
                   WHERE t.task_id = ? AND u.state = 'accepted'""",
                (task_id,),
            )
            row = cursor.fetchone()
            return dict(row) if row is not None else None

    def get_active_local_upload_for_reprocess(
        self,
        cursor,
        *,
        view_token: str,
        owner_user_id: str,
        root_task_id: str,
        media_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Authorize one upload child inside the caller's immediate transaction."""
        now_text = datetime.datetime.now(datetime.timezone.utc).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        cursor.execute(
            """SELECT u.* FROM local_uploads u
               JOIN task_status root ON root.task_id = u.root_task_id
               WHERE u.view_token = ? AND u.owner_user_id = ?
                 AND u.root_task_id = ? AND u.media_id = ?
                 AND u.state = 'accepted' AND u.revoked_at IS NULL
                 AND root.platform = 'local_upload' AND root.media_id = u.media_id
                 AND root.view_token = ''
                 AND ((u.retention = 'never' AND u.expires_at IS NULL)
                   OR (u.retention = '30d' AND (
                       u.expires_at > ? OR
                       (u.expires_at IS NULL AND root.status NOT IN ('success', 'failed'))
                   )))""",
            (view_token, owner_user_id, root_task_id, media_id, now_text),
        )
        row = cursor.fetchone()
        return dict(row) if row is not None else None

    def set_local_upload_error(self, upload_id: str, error_code: str) -> None:
        with self._get_cursor() as cursor:
            cursor.execute(
                "UPDATE local_uploads SET error_code = ? WHERE upload_id = ?",
                (error_code, upload_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("local upload does not exist")

    def release_unaccepted_local_upload(self, upload_id: str) -> bool:
        """Delete one receiving-only upload intent if it has not been accepted."""
        with self._get_cursor() as cursor:
            cursor.execute("BEGIN IMMEDIATE")
            cursor.execute(
                """DELETE FROM local_uploads
                   WHERE upload_id = ? AND state = 'receiving' AND root_task_id IS NULL""",
                (upload_id,),
            )
            return cursor.rowcount == 1

    def get_local_upload_by_id(self, upload_id: str) -> Optional[Dict[str, Any]]:
        with self._get_cursor() as cursor:
            cursor.execute(
                """SELECT u.*, t.status AS root_status FROM local_uploads u
                   LEFT JOIN task_status t ON t.task_id = u.root_task_id
                   WHERE u.upload_id = ?""",
                (upload_id,),
            )
            row = cursor.fetchone()
            return dict(row) if row is not None else None

    def get_local_upload_by_owner_key(
        self, owner_user_id: str, idempotency_key: str
    ) -> Optional[Dict[str, Any]]:
        with self._get_cursor() as cursor:
            cursor.execute(
                """SELECT u.*, t.status AS root_status FROM local_uploads u
                   LEFT JOIN task_status t ON t.task_id = u.root_task_id
                   WHERE u.owner_user_id = ? AND u.idempotency_key = ?""",
                (owner_user_id, idempotency_key),
            )
            row = cursor.fetchone()
            return dict(row) if row is not None else None

    def get_local_upload_by_view_token(
        self, view_token: str
    ) -> Optional[Dict[str, Any]]:
        if not view_token or not view_token.startswith("upload_"):
            return None
        with self._get_cursor() as cursor:
            cursor.execute(
                """SELECT u.*, t.status AS root_status, t.url AS root_url,
                          t.download_url AS root_download_url, t.platform AS root_platform,
                          t.media_id AS root_media_id, t.use_speaker_recognition AS root_speaker,
                          t.title AS root_title, t.created_at AS root_created_at,
                          t.completed_at AS root_completed_at, t.error_message AS root_error,
                          t.llm_config AS root_llm_config, t.calibration_status,
                          t.summary_status, t.chapters_status
                   FROM local_uploads u
                   JOIN task_status t ON t.task_id = u.root_task_id
                   WHERE u.view_token = ?""",
                (view_token,),
            )
            row = cursor.fetchone()
            return dict(row) if row is not None else None

    @staticmethod
    def local_upload_share_is_active(
        upload: Dict[str, Any], now: Optional[datetime.datetime] = None
    ) -> bool:
        if upload.get("state") != "accepted" or upload.get("revoked_at") is not None:
            return False
        if upload.get("retention") == "never":
            return upload.get("expires_at") is None
        expires_at = upload.get("expires_at")
        if not expires_at:
            return upload.get("root_status") not in {"success", "failed", None}
        # Local import avoids a module-import cycle and preserves the original
        # staticmethod's explicit CacheManager reference.
        from .cache_manager import CacheManager

        now_text = CacheManager._utc_sql_timestamp(
            now or datetime.datetime.now(datetime.timezone.utc)
        )
        return expires_at > now_text

    def revoke_local_upload(
        self, upload_id: str, *, now: Optional[datetime.datetime] = None
    ) -> Dict[str, Any]:
        revoked_at = self._utc_sql_timestamp(
            now or datetime.datetime.now(datetime.timezone.utc)
        )
        with self._get_cursor() as cursor:
            cursor.execute(
                "UPDATE local_uploads SET revoked_at = COALESCE(revoked_at, ?) WHERE upload_id = ?",
                (revoked_at, upload_id),
            )
            if cursor.rowcount == 0:
                raise ValueError("local upload does not exist")
            cursor.execute("SELECT * FROM local_uploads WHERE upload_id = ?", (upload_id,))
            return dict(cursor.fetchone())

    @staticmethod
    def _has_active_local_upload_for_task(cursor, task_id: str, now_text: str) -> bool:
        cursor.execute(
            """SELECT 1 FROM local_uploads
               WHERE root_task_id = ? AND state = 'accepted' AND revoked_at IS NULL
                 AND ((retention = 'never' AND expires_at IS NULL)
                      OR (retention = '30d' AND expires_at > ?))
               LIMIT 1""",
            (task_id, now_text),
        )
        return cursor.fetchone() is not None

    @staticmethod
    def _has_active_local_upload_for_media(cursor, platform: str, media_id: str, now_text: str) -> bool:
        if platform != "local_upload":
            return False
        cursor.execute(
            """SELECT 1 FROM local_uploads u
               JOIN task_status t ON t.task_id = u.root_task_id
               WHERE u.media_id = ? AND t.platform = 'local_upload'
                 AND u.state = 'accepted' AND u.revoked_at IS NULL
                 AND ((u.retention = 'never' AND u.expires_at IS NULL)
                      OR (u.retention = '30d' AND u.expires_at > ?))
               LIMIT 1""",
            (media_id, now_text),
        )
        return cursor.fetchone() is not None
