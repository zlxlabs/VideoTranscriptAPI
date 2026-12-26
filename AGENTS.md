risk-tier: saas

过程中请使用中文和我沟通，但 console 里请优先使用英文。

浏览器验证政策：真实 Chromium 回归保持阻断；本开源仓不接维护者私有 PWRS 服务，也不要求 PWRS_REPORTER_TOKEN；失败证据由本仓 Browser regression workflow 上传 GitHub Actions artifact。

verify-remote: gate.yml
verify-remote-main: quality-main.yml
verify-remote-evidence: quality-main.yml / quality-main :: QUALITY-MAIN-TESTED-EVIDENCE-V1 sha=(?P<sha>[0-9a-f]{40}) mode=make-test

# Repository Guidelines

## Build, Test, and Development Commands

### Using uv (Recommended)

```bash
# Install uv (if not already installed)
pip install uv

# Sync dependencies (auto-creates .venv)
uv sync

# Start the API when transcription backends are reachable
uv run python main.py --start

# Local/gate entry: `pytest -q tests`, skipping `tests/manual`.
# Scope source of truth: tests/README.md
make test

# Manual concurrent load against a local API (optional extra: perf)
uv run --extra perf python scripts/perf/concurrent_load.py

# Manual transcription of one local media file
uv run python tests/manual/test_transcribe.py <audio_path>

# Add new dependencies
uv add <package-name>

# Update lockfile
uv lock
```

## Coding Style & Naming Conventions
Route logging through `video_transcript_api.utils.logging.setup_logger`. Logs default to `./logs/app.log`; `config.example.jsonc` overrides this to `./data/logs/app.log`. Test scripts must use ASCII-only English console output (no emoji or Chinese).

## Design and workflow
- Run Python code in a configured virtual environment.
- Prefer a single programming language; avoid unnecessary language mixing.
- Consider cross-platform compatibility, especially paths and text encoding.
- Run `make lint` (ruff F821); CI quality-main invokes it.

## Testing Guidelines

## Commit & Pull Request Guidelines

## Security & Configuration Notes

ui-evidence-exempt: 2026-10-30 本仓 ui-browser.yml 未接 gate-hub ui-evidence-publish，PR 评论无可点录屏链接 (#282)
