# Security threat model

## Trust boundaries
Public share pages, OG cards and protected action entry points cross into the application. API authentication and user tokens cross the client/server boundary. External video platforms and media resolution/downloads (BBDown, MediaResolver and LLM API) cross the network boundary. Container builds and operational deployments span `docker/`, `config/`, `scripts/` and `.github/`.

## Security invariants
1. Protected actions and administrative/user APIs must validate credentials and prevent unauthorized reads, writes and triggering other users' jobs.
2. External video and media URL resolution and downloads must prevent SSRF, internal network probing and command injection.
3. Share pages, transcripts and summaries must retain HTML auto-escaping; unescaped external content must not cause XSS.
4. API keys, user tokens, cookies and runtime configuration (`config/config.jsonc`, `config/users.json`, `.env*`) must never enter logs, commits or Docker images.

## Sensitive assets
User authentication tokens and `config/users.json`; LLM, ASR and media platform API credentials and cookies; user transcripts and cached data.

## Review boundary
`.gate/security-review-paths` filters PRs for security review; `tests/unit/test_security_contract_and_guards.py` mechanically enforces a complete partition of the production surface.
