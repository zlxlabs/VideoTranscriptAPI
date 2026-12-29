"""Enforce the cache package's dependency direction."""

import ast
from pathlib import Path


def test_cache_does_not_import_api():
    cache_dir = Path(__file__).resolve().parents[2] / "src/video_transcript_api/cache"
    violations = []
    for path in cache_dir.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        package = ["video_transcript_api", "cache", *path.relative_to(cache_dir).parts[:-1]]
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [alias.name.split(".") for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                prefix = package[:len(package) - node.level + 1] if node.level else []
                base = prefix + (node.module.split(".") if node.module else [])
                modules = [base] + [base + alias.name.split(".") for alias in node.names]
            else:
                continue
            if any("video_transcript_api" in m and m[m.index("video_transcript_api") + 1:m.index("video_transcript_api") + 2] == ["api"] for m in modules):
                violations.append(f"{path}:{node.lineno}")
    assert not violations, violations
