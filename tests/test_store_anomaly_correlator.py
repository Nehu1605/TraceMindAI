from tests.conftest import S, T0, make_settings
from tests.synth import load, shop_trace
from tracemind.anomaly import AnomalyDetector
from tracemind.correlator import correlate
from tracemind.normalize import normalize_log, normalize_span
from tracemind.store import Store


def test_store_dedup_and_persistence(tmp_path):
    p = str(tmp_path / "t.db")
    st = Store(p)
    sp, lg = shop_trace(T0)
    spans = [normalize_span(x) for x in sp]; logs = [normalize_log(x) for x in lg]
    assert st.insert_spans(spans) == 7 and st.insert_spans(spans) == 0       # duplicate prevention
    assert st.insert_logs(logs) == len(logs) and st.insert_logs(logs) == 0
    st.close()
    st2 = Store(p)                                                          # persistence after restart
    assert len(st2.spans_in_window(T0 - S, T0 + S)) == 7
    assert st2.spans_in_window(T0 - S, T0 + S)[0]["start_ns"] > 0           # timestamps stored as ns ints
    assert st2.ping()[0]


def test_dependency_edges_derived_from_traces():
    st = Store(); load(st, T0, 2, 2)
    e = {(x["caller"], x["callee"]) for x in st.dependency_edges(T0 - S, T0 + 10 * S)}
    assert e == {("user-service", "checkout-service"), ("checkout-service", "payment-service"), ("payment-service", "database-service")}


def _det(st, now, **kw):
    return AnomalyDetector(st, make_settings(**kw)).detect(now)


def test_no_anomaly_when_healthy():
    st = Store(); load(st, T0, 70, 5)
    assert _det(st, T0 + 70 * S) == []


def test_5xx_spike_detected_with_severity():
    st = Store(); load(st, T0, 60, 5); load(st, T0 + 60 * S, 10, 5, fault="db_down")
    a = _det(st, T0 + 70 * S)
    types = {(x["service"], x["type"]) for x in a}
    assert ("database-service", "http_5xx_spike") in types
    assert all(x["severity"] == "critical" for x in a if x["type"] == "http_5xx_spike")
    d = next(x for x in a if x["service"] == "database-service")
    assert d["details"]["window_error_rate"] == 1.0 and d["details"]["baseline_error_rate"] == 0.0 and d["window_start_ns"] < d["detected_ns"]


def test_latency_spike_detected_only_on_slow_service():
    st = Store(); load(st, T0, 60, 5); load(st, T0 + 60 * S, 10, 5, fault="latency")
    a = _det(st, T0 + 70 * S)
    lat = {x["service"] for x in a if x["type"] == "latency_spike"}
    assert "payment-service" in lat and "database-service" not in lat
    assert not [x for x in a if x["type"] == "http_5xx_spike"]


def test_min_requests_guard_and_empty_store():
    assert _det(Store(), T0) == []
    st = Store(); load(st, T0 + 60 * S, 1, 3, fault="db_down")      # only 3 requests -> below min
    assert _det(st, T0 + 70 * S, detect_min_requests=8) == []


def test_service_unavailable_and_volume_change():
    st = Store(); load(st, T0, 60, 5)
    a = _det(st, T0 + 80 * S)                                        # silence for the whole window
    assert {x["type"] for x in a} == {"service_unavailable"}
    st2 = Store(); load(st2, T0, 60, 5); load(st2, T0 + 60 * S, 10, 25)
    assert any(x["type"] == "request_volume_change" for x in _det(st2, T0 + 70 * S))


def _incident(anoms, now):
    return {"id": "INC-T", "anomalies": anoms, "window_start_ns": now - 40 * S, "window_end_ns": now + 5 * S, "detected_ns": now}


def test_correlation_exact_links_and_gaps():
    st = Store(); load(st, T0, 60, 5); load(st, T0 + 60 * S, 5, 5, fault="db_down")
    now = T0 + 66 * S
    inc = _incident(_det(st, now), now)
    c = correlate(st, inc, make_settings())
    assert c["failing_traces"] and c["quality"] > 0.85
    methods = {v["method"] for v in c["log_links"].values()}
    assert methods == {"trace_id+span_id"}
    db = [s for s in c["spans"] if s["service"] == "database-service" and s["is_error"]][0]
    assert db["has_error_child"] is False
    pay = [s for s in c["spans"] if s["service"] == "payment-service" and s["kind"] == "SERVER" and s["is_error"]][0]
    assert pay["has_error_child"] is True
    assert any(g["type"] == "no_stored_metrics" for g in c["gaps"])


def test_correlation_without_trace_ids_is_heuristic_and_flagged():
    st = Store()
    load(st, T0, 60, 5); load(st, T0 + 60 * S, 5, 5, fault="db_down", drop_trace_ids_in_logs=True)
    now = T0 + 66 * S
    c = correlate(st, _incident(_det(st, now), now), make_settings())
    err = [l for l in c["logs"] if l["severity"] == "ERROR"]
    assert err
    links = [c["log_links"][l["id"]] for l in err]
    assert {v["method"] for v in links} <= {"time_service_heuristic", "none"}       # never claims an exact link
    assert all(v["confidence"] <= 0.4 for v in links)
    assert any(g["type"] == "logs_without_trace_id" for g in c["gaps"]) and c["quality"] < 1


def test_correlation_orphan_spans_and_no_data():
    st = Store(); sp, _ = shop_trace(T0)
    st.insert_spans([normalize_span(x) for x in sp if x["service"] != "payment-service"])   # payment spans missing
    c = correlate(st, _incident([], T0 + S), make_settings())
    assert any(g["type"] == "orphan_spans" for g in c["gaps"])
    empty = correlate(Store(), _incident([], T0), make_settings())
    assert {g["type"] for g in empty["gaps"]} >= {"no_traces", "no_logs"}


def test_incidents_and_reports_persist_across_restart(tmp_path):
    from tests.test_rca_scenarios import T0 as _T0  # noqa: F401
    from tracemind.graph import MemoryGraphStore
    from tracemind.pipeline import Pipeline
    db = str(tmp_path / "p.db")
    p = Pipeline(make_settings(db_path=db), graph=MemoryGraphStore())
    load(p.store, T0, 60, 5); load(p.store, T0 + 60 * S, 10, 5, fault="db_down")
    p.detect_and_investigate(T0 + 70 * S)
    iid = p.store.list_incidents()[0]["id"]; p.store.close()
    p2 = Pipeline(make_settings(db_path=db), graph=MemoryGraphStore())
    assert p2.store.get_incident(iid)["status"] == "rca_complete"
    assert p2.store.get_report(iid)["root_cause_service"] == "database-service"
    assert p2.store.list_remediations(iid)


def test_latency_noise_guard_min_p95():
    """A 3x relative jump that stays below the absolute floor (100 ms -> 350 ms) must not alert by default."""
    from tests.synth import MS
    st = Store()
    for i in range(300):
        sp, _ = shop_trace(T0 + i * 200 * MS)                      # baseline: ~25 ms requests
        st.insert_spans([normalize_span(x) for x in sp])
    for i in range(60):
        sp, _ = shop_trace(T0 + 60 * S + i * 160 * MS)
        for x in sp:                                                # stretch every span by 330 ms (user-visible p95 ~ 360 ms)
            x["end_ns"] += 330 * MS
        st.insert_spans([normalize_span(x) for x in sp])
    now = T0 + 70 * S
    assert [a for a in _det(st, now) if a["type"] == "latency_spike"] == []
    assert any(a["type"] == "latency_spike" for a in _det(st, now, detect_latency_min_ms=100))
