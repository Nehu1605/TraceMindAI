"""Neo4j implementation. Labels / relationship types are validated against an allow-list
(they cannot be parameterised in Cypher); all values are passed as query parameters.

NOTE: this adapter could not be run against a live Neo4j server in the build sandbox
(no Docker / no Neo4j download). Run `python scripts/verify_neo4j.py` against your server."""
from __future__ import annotations
import json

from .base import GraphStore, clean_props


class Neo4jGraphStore(GraphStore):
    name = "neo4j"

    def __init__(self, uri, user, password, database="neo4j"):
        self.uri, self.database = uri, database
        self._driver = None
        self._auth = (user, password)
        self._schema_ready = False

    def _drv(self):
        if self._driver is None:
            from neo4j import GraphDatabase
            self._driver = GraphDatabase.driver(self.uri, auth=self._auth, connection_timeout=3,
                                                max_transaction_retry_time=3)
        return self._driver

    def _run(self, query, **params):
        with self._drv().session(database=self.database) as s:
            return list(s.run(query, **params))

    def ping(self):
        try:
            self._drv().verify_connectivity()
            self._run("RETURN 1 AS ok")
            self._ensure_schema()
            return True, f"connected to {self.uri}"
        except Exception as e:  # noqa: BLE001
            self.close()
            return False, f"{type(e).__name__}: {e}"[:300]

    def _ensure_schema(self):
        if self._schema_ready:
            return
        from .base import NODE_LABELS
        for lbl in NODE_LABELS:
            self._run(f"CREATE CONSTRAINT {lbl.lower()}_id IF NOT EXISTS FOR (n:{lbl}) REQUIRE n.id IS UNIQUE")
        self._schema_ready = True

    def merge_node(self, label, node_id, props):
        self.check(label=label)
        self._ensure_schema()
        self._run(f"MERGE (n:{label} {{id:$id}}) SET n += $props", id=node_id, props=clean_props(props))

    def merge_rel(self, rel, src, dst, props=None):
        self.check(rel=rel); self.check(label=src[0]); self.check(label=dst[0])
        self._run(
            f"MATCH (a:{src[0]} {{id:$sid}}), (b:{dst[0]} {{id:$did}}) "
            f"MERGE (a)-[r:{rel}]->(b) SET r += $props", sid=src[1], did=dst[1], props=clean_props(props or {}))

    def incident_subgraph(self, incident_id):
        rows = self._run(
            "MATCH (i:Incident {id:$id}) "
            "OPTIONAL MATCH (n)-[:ASSOCIATED_WITH_INCIDENT]->(i) "
            "WITH i, collect(DISTINCT n) AS ns "
            "WITH [i] + [x IN ns WHERE x IS NOT NULL] AS all "
            "UNWIND all AS a "
            "OPTIONAL MATCH (a)-[r]->(b) WHERE b IN all "
            "RETURN a.id AS aid, labels(a)[0] AS alabel, properties(a) AS aprops, "
            "type(r) AS rtype, properties(r) AS rprops, b.id AS bid, labels(b)[0] AS blabel", id=incident_id)
        nodes, edges = {}, []
        for r in rows:
            nodes[r["aid"]] = {"id": r["aid"], "label": r["alabel"], "props": dict(r["aprops"])}
            if r["rtype"]:
                edges.append({"source": r["aid"], "target": r["bid"], "source_label": r["alabel"],
                              "target_label": r["blabel"], "type": r["rtype"], "props": dict(r["rprops"] or {})})
        return {"nodes": list(nodes.values()), "edges": edges}

    def _closure(self, service, forward, max_depth):
        depth = max(1, min(int(max_depth), 10))
        pat = "(a:Service {id:$sid})-[:SERVICE_CALLS*1..%d]->(b:Service)" if forward \
            else "(b:Service)-[:SERVICE_CALLS*1..%d]->(a:Service {id:$sid})"
        rows = self._run(
            f"MATCH p={pat % depth} WHERE a <> b "
            "RETURN b.id AS service, min(length(p)) AS depth ORDER BY depth, service", sid=f"service:{service}")
        return [{"service": r["service"].split("service:", 1)[-1], "depth": r["depth"]} for r in rows]

    def dependency_closure(self, service, max_depth=6):
        return self._closure(service, True, max_depth)

    def callers_closure(self, service, max_depth=6):
        return self._closure(service, False, max_depth)

    def counts(self):
        nodes = {r["l"]: r["c"] for r in self._run("MATCH (n) RETURN labels(n)[0] AS l, count(*) AS c")}
        rels = {r["t"]: r["c"] for r in self._run("MATCH ()-[r]->() RETURN type(r) AS t, count(*) AS c")}
        return {"nodes": nodes, "relationships": rels, "total_nodes": sum(nodes.values()),
                "total_relationships": sum(rels.values())}

    def clear(self):
        self._run("MATCH (n) DETACH DELETE n")

    def close(self):
        if self._driver is not None:
            try:
                self._driver.close()
            finally:
                self._driver = None
