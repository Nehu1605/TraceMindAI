# Deployment & security notes

## Single user (default)
`python -m tracemind.app` - no accounts; optional `API_KEY` protects `/api` and `/v1`. Same as before.

## Multi-user with workspaces (AUTH_ENABLED=true)
Environment (secrets may be supplied as `NAME_FILE=/run/secrets/name`):

| Variable | Purpose |
|---|---|
| `AUTH_ENABLED=true` | turn on login, roles, workspaces |
| `ADMIN_USERNAME`, `ADMIN_PASSWORD[_FILE]` | first admin (created only when no user exists); min. 10 chars |
| `AUTH_SECRET[_FILE]` | HMAC key for sessions. If empty a random key is used and sessions end at restart |
| `AUTH_DB_PATH`, `WORKSPACE_DB_DIR` | control-plane DB and per-workspace telemetry DBs (hard isolation) |
| `RATE_LIMIT_PER_MIN`, `INGEST_RATE_LIMIT_PER_MIN`, `MAX_INFLIGHT_INGEST` | rate limits / backpressure (429 / 503 + Retry-After) |
| `MASK_TELEMETRY` (default true), `MASK_PII` | mask secrets (and e-mails/cards) in logs/spans at ingest |
| `RETENTION_DAYS`, `INCIDENT_RETENTION_DAYS` | raw telemetry retention; incident windows are kept |
| `NOTIFY_WEBHOOK_URL`, `NOTIFY_MIN_SEVERITY`, `NOTIFY_SMTP_*` | notifications |
| `EMBED_MODEL` | Ollama/OpenAI-compatible embedding model for incident similarity (empty = built-in hashing embedder) |

Roles: **admin** (everything incl. users, keys, audit), **engineer** (read, investigate, lifecycle edits, approve/reject/execute remediations), **viewer** (read only).
Telemetry sources use **ingestion keys** (`tmk_...`, created per workspace, shown once, stored hashed, rotatable with a grace period, revocable). Point exporters at
`OTEL_EXPORTER_OTLP_HEADERS=x-api-key=tmk_...`. A key can only write to `/v1/*` of its own workspace.

Isolation model: a request is served by the pipeline of the workspace in its credentials; there is no workspace id in the URL to tamper with. Each workspace has its own
SQLite file and its own graph (Neo4j database `tm<workspace>` when your Neo4j supports multiple databases, otherwise an in-memory graph - visible on the Graph tab).

## HTTPS
TraceMind does not terminate TLS by itself unless `SSL_CERTFILE`/`SSL_KEYFILE` are set. Preferred: `docker compose -f docker-compose.prod.yml up -d` (Caddy gets certificates automatically).
This compose file has **not been run** by the author of this change - treat it as a starting point and check `/api/health` over HTTPS after start-up.

## What is NOT covered
Password reset flow, SSO/OIDC, per-user API tokens, encryption of SQLite files at rest, signed audit logs, and WAF-level protections. TOTP secrets are stored in the control-plane DB in clear text (protect that file).
