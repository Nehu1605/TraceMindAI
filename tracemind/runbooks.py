"""Deterministic, evidence-independent runbook knowledge: concrete investigation/fix steps per cause type.
These are generic engineering guidance (not LLM output). They are attached to recommendations; nothing here is executed."""
RUNBOOKS = {
    "database_error": {
        "summary": "A database operation failed (lock, deadlock, constraint or query error).",
        "steps": [
            "Open the failing DB span: read the statement/operation and the exception text (e.g. 'database is locked').",
            "Look for long-running transactions or a writer holding a lock; check for missing indexes or lock-heavy migrations.",
            "For SQLite: avoid concurrent writers on one file, enable WAL mode and a busy_timeout, or move to a client/server database.",
            "Check recent schema migrations or query changes in the latest deployment.",
            "Short-term mitigation: terminate the blocking session/transaction, retry with backoff, or roll back the change."],
        "category": "investigate"},
    "database_connection_failure": {
        "summary": "The service cannot obtain a working database connection.",
        "steps": [
            "Check the database process/instance is up and accepting connections (e.g. `pg_isready -h <host>` or your cloud console).",
            "Check connection-pool saturation: active vs max connections; look for leaked connections and long transactions.",
            "Verify network path, DNS, security groups/firewall and TLS between the failing service and the database.",
            "Check credentials/secret rotation and recent config changes to the connection string.",
            "If a deployment preceded the failure, compare its DB config/pool settings with the previous version.",
            "Short-term mitigation: restart the pool/service, raise `max_connections` carefully, or fail over to a replica."],
        "category": "config_check"},
    "timeout": {
        "summary": "Calls between services are exceeding their time budget.",
        "steps": [
            "Identify the slowest callee in the cited trace (largest self time) - the timeout is usually a symptom there.",
            "Check callee saturation (CPU, threads, queue depth) and its own downstream dependencies.",
            "Review timeout/retry settings: retries without backoff can amplify an overload (retry storm).",
            "Add or verify circuit breakers so callers fail fast instead of piling up.",
            "Short-term mitigation: scale the callee out, shed load, or temporarily raise the caller timeout."],
        "category": "investigate"},
    "resource_exhaustion": {
        "summary": "The service ran out of memory, disk or similar resource.",
        "steps": [
            "Check memory/disk trend for the service (see the Metrics tab and Prometheus): steady growth suggests a leak.",
            "Capture a heap/profile snapshot before restarting if possible.",
            "Compare container/host limits with observed usage; look for OOM-kill events in the orchestrator.",
            "Check the latest deployment for new caches, unbounded queues or large payload handling.",
            "Short-term mitigation: restart the instance (accepting the loss of evidence), raise limits, or roll back."],
        "category": "investigate"},
    "unhandled_exception": {
        "summary": "The service raised an unhandled error while serving requests.",
        "steps": [
            "Open the cited error spans and logs; read the exception type and stack trace.",
            "Find which request attributes are common to the failing traces (endpoint, customer, payload shape).",
            "Compare with the last deployed version/commit for the same code path.",
            "Reproduce with the failing input in a staging environment and add a regression test.",
            "Short-term mitigation: roll back the change, disable the feature flag, or add input validation/guard."],
        "category": "investigate"},
    "latency_regression": {
        "summary": "The service spends abnormally long in its own code (self time), not in downstream calls.",
        "steps": [
            "Check CPU saturation and run queue for the service (`top`, container CPU throttling, GC pauses).",
            "Profile the slow operation (flame graph); look for new loops, N+1 queries, lock contention or sync I/O.",
            "Compare p95 before/after the last deployment; check for noisy neighbours on the host.",
            "Check thread/connection pools for exhaustion causing queueing inside the service.",
            "Short-term mitigation: scale out, shed non-critical load, or roll back the change."],
        "category": "investigate"},
    "application_error": {
        "summary": "The service returns 5xx errors for some or all requests.",
        "steps": [
            "Review the cited 5xx spans and error logs for the failing operation.",
            "Check whether errors are intermittent (a fraction of requests) or total, and which inputs/customers are affected.",
            "Check dependencies' health (database, cache, third-party APIs) and recent configuration changes.",
            "Compare with the previous deployment; consider a canary rollback if the error rate started with a release.",
            "Short-term mitigation: roll back, restart unhealthy instances, or enable a fallback path."],
        "category": "investigate"},
}
GENERIC = {"summary": "Insufficient evidence for a specific cause.", "category": "investigate",
           "steps": ["Verify every service exports traces AND logs with trace context (W3C traceparent) propagated across calls.",
                     "Verify logs carry trace_id/span_id (use the OpenTelemetry logging instrumentation).",
                     "Widen the incident window or collect Prometheus metrics for the affected services.",
                     "Re-run the investigation once telemetry is complete."]}
