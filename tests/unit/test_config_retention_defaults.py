"""Guard the shipped retention template against contradictory defaults."""

from pathlib import Path

import commentjson


def test_example_retention_defaults():
    path = Path(__file__).resolve().parents[2] / "config" / "config.example.jsonc"
    storage = commentjson.loads(path.read_text(encoding="utf-8"))["storage"]
    cache_days = storage["cache_retention_days"]
    task_days = storage["task_status_retention_days"]

    # Respect 0-means-forever semantics (never compare 0 as shorter than positive days).
    assert (
        task_days == 0
        if cache_days == 0
        else (task_days == 0 or task_days >= cache_days)
    )
    assert cache_days == 360
    assert task_days == 360
