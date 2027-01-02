"""Shared SQL task attribution predicates for audit history and search."""

from typing import Optional

# Endpoints that create a new task_id and are therefore eligible to establish
# history/summary ownership as a *legacy* fallback -- used by the tenancy
# conditions in routes/audit.py and services/search.py. Must stay in sync with
# the literal endpoint strings routes/tasks.py passes to
# audit_logger.log_api_call() in transcribe_video()/recalibrate() --
# deliberately excludes f"/api/task/{task_id}" (read-only polling).
SUBMISSION_ENDPOINTS = ("/api/transcribe", "/api/recalibrate")


def _submission_log_join_condition() -> tuple[str, list]:
    """Build the ON clause restricting LEFT JOIN api_audit_logs to submissions."""
    placeholders = ",".join("?" for _ in SUBMISSION_ENDPOINTS)
    return f"a.endpoint IN ({placeholders})", list(SUBMISSION_ENDPOINTS)


def _task_attribution_condition(user_id: Optional[str]) -> tuple[str, list]:
    """Build the authoritative ownership predicate on task_audit_snapshots s."""
    condition = "(s.submitted_by = ? OR (s.submitted_by IS NULL AND a.user_id = ?))"
    params = [user_id, user_id]
    return condition, params
