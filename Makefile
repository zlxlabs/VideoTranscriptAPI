.PHONY: test lint

lint:
	uv run --with ruff ruff check src tests --select F821
	@if [ -n "$${FILE_SIZE_RATCHET_BASE:-}" ]; then \
		python3 scripts/lint/file_size_ratchet.py --base "$${FILE_SIZE_RATCHET_BASE}"; \
	else \
		python3 scripts/lint/file_size_ratchet.py; \
	fi

test:
	@set -e; created=0; if [ ! -f config/config.jsonc ]; then cp config/config.example.jsonc config/config.jsonc; created=1; fi; trap 'if [ "$$created" = 1 ]; then rm -f config/config.jsonc; fi' EXIT; uv sync --frozen; uv run --frozen pytest -q -n 4 --dist loadfile tests
