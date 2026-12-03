import os
import pytest

from tests.conftest import S, T0, make_settings
from tests.synth import load
from tracemind.anomaly import AnomalyDetector
from tracemind.correlator import correlate
from tracemind.graph import MemoryGraphStore, Neo4jGraphStore, make_graph
from tracemind.graph.builder import build_incident_graph
from tracemind.store import Store


def built(graph):
    st = Store(); load(st, T0, 60, 5); load(st, T0 + 60 * S, 5, 5, fault="db_down")
    now = T0 + 66 * S
    anoms = AnomalyDetector(st, make_settings()).detect(now)
    inc = {"id": "INC-G", "service": "database-service", "severity": "critical", "status": "detected", "anomalies": anoms,
           "window_start_ns": now - 40 * S, "window_end_ns": now + 5 * S, "detected_ns": now}
    corr = correlate(st, inc, make_settings())
    return inc, corr, build_incident_graph(graph, inc, corr)


def test_nodes_relationships_timestamps_and_idempotency():
    g = MemoryGraphStore(); inc, corr, w = built(g)
    c1 = g.counts()
    for lbl in ("Service", "Incident", "Trace", "Span", "LogEvent", "Anomaly", "Error"):
        assert c1["nodes"].get(lbl, 0) >= 1, lbl
    for rel in ("SERVICE_CALLS", "DEPENDS_ON", "PRODUCED_SPAN", "HAS_SPAN", "CHILD_OF", "GENERATED_LOG", "EXPERIENCED_ERROR",
                "DETECTED_ANOMALY", "OCCURRED_BEFORE", "ASSOCIATED_WITH_INCIDENT"):
        assert c1["relationships"].get(rel, 0) >= 1, rel
    build_incident_graph(g, inc, corr)                         # rebuild: MERGE semantics -> no duplicates
    assert g.counts() == c1
    sub = g.incident_subgraph("INC-G")
    spans = [n for n in sub["nodes"] if n["label"] == "Span"]
    assert spans and all(isinstance(n["props"]["ts_ns"], int) and n["props"]["ts"].endswith("+00:00") for n in spans)
    ob = [e for e in sub["edges"] if e["type"] == "OCCURRED_BEFORE"]
    assert ob and all(e["props"]["delta_ms"] >= 0 for e in ob)
    assert g.incident_subgraph("nope") == {"nodes": [], "edges": []}


def test_traversal_both_directions():
    g = MemoryGraphStore(); built(g)
    assert [x["service"] for x in g.dependency_closure("user-service")] == ["checkout-service", "payment-service", "database-service"]
    assert {x["service"] for x in g.callers_closure("database-service")} == {"payment-service", "checkout-service", "user-service"}
    assert g.dependency_closure("database-service") == [] and g.dependency_closure("ghost") == []


def test_schema_guard_and_missing_nodes():
    g = MemoryGraphStore()
    with pytest.raises(ValueError):
        g.merge_node("Bogus) DETACH DELETE (n", "x", {})
    with pytest.raises(ValueError):
        g.merge_rel("SERVICE_CALLS", ("Service", "a"), ("Service", "b"))


def test_make_graph_fallback_is_explicit_when_neo4j_down():
    s = make_settings(graph_backend="neo4j", neo4j_uri="bolt://127.0.0.1:1", graph_fallback_to_memory=True)
    g, info = make_graph(s)
    assert g.name == "memory" and info["fallback"] is True and "unavailable" in info["note"]
    s2 = make_settings(graph_backend="neo4j", neo4j_uri="bolt://127.0.0.1:1", graph_fallback_to_memory=False)
    g2, info2 = make_graph(s2)
    assert g2.name == "neo4j" and g2.ping()[0] is False


NEO = os.getenv("NEO4J_URI")


@pytest.mark.skipif(not NEO, reason="BLOCKED: no Neo4j server (set NEO4J_URI/NEO4J_USER/NEO4J_PASSWORD to run)")
def test_real_neo4j_roundtrip():
    g = Neo4jGraphStore(NEO, os.getenv("NEO4J_USER", "neo4j"), os.getenv("NEO4J_PASSWORD", ""))
    assert g.ping()[0]
    g.clear(); inc, corr, _ = built(g); c1 = g.counts()
    build_incident_graph(g, inc, corr); assert g.counts() == c1        # idempotent
    mem = MemoryGraphStore(); built(mem)
    assert c1["nodes"] == mem.counts()["nodes"]                          # same graph as the reference implementation
    assert [x["service"] for x in g.dependency_closure("user-service")] == ["checkout-service", "payment-service", "database-service"]
    sub = g.incident_subgraph("INC-G"); assert sub["nodes"] and sub["edges"]
    g.close()
