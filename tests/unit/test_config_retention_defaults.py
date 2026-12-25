"""Guard the shipped retention template against contradictory defaults."""

from pathlib import Path

import commentjson


def test_example_retention_defaults():
    path = Path(__file__).resolve().parents[2] / "config" / "config.example.jsonc"
    storage = commentjson.loads(path.read_text(encoding="utf-8"))["storage"]
    assert storage["cache_retention_days"] == 360
    assert storage["task_status_retention_days"] >= storage["cache_retention_days"]
