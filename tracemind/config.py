"""Configuration. Everything comes from environment variables (see .env.example).
No secrets are hardcoded; the LLM model name is configuration, not code."""
from __future__ import annotations
import os
from dataclasses import dataclass


def _env(name: str, default, cast=str):
    raw = os.getenv(name)
    file_ref = os.getenv(name + "_FILE")      # Docker/Kubernetes-style secret file: NAME_FILE=/run/secrets/name
    if (raw is None or raw == "") and file_ref:
        try:
            with open(file_ref, encoding="utf-8") as fh:
                raw = fh.read().strip()
        except OSError as e:
            raise ValueError(f"Cannot read {name}_FILE={file_ref!r}: {e}")
    if raw is None or raw == "":
        return default
    if cast is bool:
        return raw.strip().lower() in ("1", "true", "yes", "on")
    try:
        return cast(raw)
    except ValueError:
        raise ValueError(f"Invalid value for {name}: {raw!r}")


@dataclass
class Settings:
    # storage
    db_path: str = "tracemind.db"
    # api security (optional). If set, /api/* (except /api/health) needs X-API-Key.
    api_key: str = ""
    allow_reset: bool = False  # test-only admin reset endpoint
    # graph
    graph_backend: str = "neo4j"  # neo4j | memory
    neo4j_uri: str = "bolt://localhost:7687"
    neo4j_user: str = "neo4j"
    neo4j_password: str = ""
    neo4j_database: str = "neo4j"
    graph_fallback_to_memory: bool = True  # explicit + visible in /api/health
    # prometheus
    prometheus_url: str = ""
    # llm (OpenAI-compatible chat completions: Ollama, vLLM, llama.cpp, LM Studio...)
    llm_base_url: str = "http://localhost:11434/v1"
    llm_model: str = ""
    llm_api_key: str = ""
    llm_timeout_s: float = 180.0          # local models (Ollama) can be slow on CPU
    llm_async: bool = True                # run LLM analysis in the background; report appears instantly
    llm_auto_detect: bool = True          # if LLM_MODEL is empty, use a model served by the endpoint (e.g. Ollama)
    llm_json_mode: bool = True            # ask for response_format=json_object (Ollama/vLLM support it)
    # anomaly detection
    detector_interval_s: float = 10.0  # 0 disables the background loop
    detect_window_s: float = 30.0
    detect_baseline_s: float = 300.0
    detect_min_requests: int = 8
    detect_error_rate: float = 0.15
    detect_error_delta: float = 0.10
    detect_latency_factor: float = 3.0
    detect_latency_floor_ms: float = 300.0   # min absolute increase over baseline p95
    detect_latency_abs_ms: float = 1500.0    # p95 limit when there is no baseline
    detect_latency_min_ms: float = 500.0     # never alert on p95 below this, however large the relative jump (noise guard)
    detect_volume_factor: float = 3.0
    detect_volume_enabled: bool = True
    auto_resolve_s: float = 300.0            # 0 disables auto-resolve
    incident_cooldown_s: float = 120.0       # anomalies within this period join the active incident
    # investigation
    window_before_s: float = 120.0
    window_after_s: float = 30.0
    deploy_lookback_s: float = 1800.0
    slow_span_floor_ms: float = 500.0
    rca_min_score: float = 0.40
    # prediction / churn
    predict_horizon_s: float = 90.0
    churn_window_s: float = 3600.0
    churn_min_requests: int = 3
    customer_attrs: str = "app.customer_id,customer.id,enduser.id,user.id,user_id,customer_id"
    # live view
    live_window_s: float = 30.0
    # chaos lab (demo services only). Disabled unless enabled explicitly.
    chaos_enabled: bool = False
    chaos_targets: str = ("user-service=http://127.0.0.1:8101,checkout-service=http://127.0.0.1:8102,"
                          "payment-service=http://127.0.0.1:8103,database-service=http://127.0.0.1:8104")
    # vcs
    github_token: str = ""
    github_api_url: str = "https://api.github.com"
    gitlab_token: str = ""
    gitlab_api_url: str = "https://gitlab.com/api/v4"
    # "service=owner/repo,other=owner/repo2" (GitHub) ; gitlab uses numeric id or path
    vcs_repos: str = ""
    vcs_provider: str = "github"
    # remediation: only dry_run is implemented in v1 (never touches infrastructure)
    remediation_executor: str = "dry_run"
    # ---- roadmap additions -------------------------------------------------------------------------------------
    # anomaly detection hardening
    detect_protect_baseline: bool = True     # never let an ACTIVE incident's data become the "healthy" baseline
    detect_recovery_windows: int = 3         # consecutive healthy windows required before recovery is verified
    # telemetry masking / AI context redaction
    mask_telemetry: bool = True              # mask secrets (passwords, tokens, keys, private keys) in ingested logs
    mask_pii: bool = False                   # additionally mask e-mail addresses / card numbers in ingested logs
    # authentication & multi-workspace (off by default: single-user mode behaves exactly as before)
    auth_enabled: bool = False
    auth_db_path: str = "tracemind-auth.db"  # control-plane DB (users, roles, ingestion keys, audit log)
    admin_username: str = ""                 # bootstrap admin (created on first start if no users exist)
    admin_password: str = ""                 # ADMIN_PASSWORD or ADMIN_PASSWORD_FILE
    auth_secret: str = ""                    # HMAC key for session tokens (AUTH_SECRET or AUTH_SECRET_FILE); random if empty
    session_ttl_s: float = 8 * 3600
    rate_limit_per_min: int = 600            # per principal/IP for /api/* (0 disables)
    ingest_rate_limit_per_min: int = 6000    # per ingestion key/IP for /v1/* (0 disables)
    max_inflight_ingest: int = 8             # backpressure: concurrent ingest requests before replying 503 + Retry-After
    workspace_db_dir: str = "workspaces"     # per-workspace SQLite files (hard isolation) when auth is enabled
    # background jobs
    jobs_workers: int = 2
    jobs_max_queue: int = 200
    jobs_max_attempts: int = 3
    # retention
    retention_days: float = 0.0              # raw telemetry older than this is purged (0 = keep forever)
    incident_retention_days: float = 90.0    # telemetry inside a (non-resolved or recent) incident window is always kept
    # notifications (all optional)
    notify_webhook_url: str = ""
    notify_min_severity: str = "high"
    notify_smtp_host: str = ""
    notify_smtp_port: int = 587
    notify_smtp_user: str = ""
    notify_smtp_password: str = ""
    notify_from: str = ""
    notify_to: str = ""
    # incident memory (embeddings for similar-incident retrieval). Empty = built-in hashing embedder (no model needed)
    embed_model: str = ""
    embed_base_url: str = ""                 # defaults to llm_base_url

    @classmethod
    def from_env(cls) -> "Settings":
        s = cls()
        for f in cls.__dataclass_fields__.values():
            default = getattr(s, f.name)
            setattr(s, f.name, _env(f.name.upper(), default, type(default)))
        return s

    def public_dict(self) -> dict:
        hidden = {"api_key", "neo4j_password", "llm_api_key", "github_token", "gitlab_token", "auth_secret", "admin_password",
                  "notify_webhook_url", "notify_smtp_password"}
        return {k: ("***" if (k in hidden and getattr(self, k)) else getattr(self, k))
                for k in self.__dataclass_fields__}
