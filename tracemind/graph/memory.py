"""In-memory implementation of the graph interface (tests / explicit non-persistent fallback)."""
from __future__ import annotations
import threading
from collections import defaultdict

from .base import GraphStore, clean_props


class MemoryGraphStore(GraphStore):
    name = "memory"

    def __init__(self):
        self._lock = threading.RLock()
        self.nodes: dict[tuple[str, str], dict] = {}
        self.rels: dict[tuple, dict] = {}

    def ping(self):
        return True, "in-memory (not persistent)"

    def merge_node(self, label, node_id, props):
        self.check(label=label)
        with self._lock:
            n = self.nodes.setdefault((label, node_id), {"id": node_id})
            n.update(clean_props(props))
            n["id"] = node_id

    def merge_rel(self, rel, src, dst, props=None):
        self.check(rel=rel)
        with self._lock:
            if src not in self.nodes or dst not in self.nodes:
                raise ValueError(f"cannot relate missing nodes {src} -> {dst}")
            r = self.rels.setdefault((rel, src, dst), {})
            r.update(clean_props(props or {}))

    def incident_subgraph(self, incident_id):
        with self._lock:
            inc = ("Incident", incident_id)
            if inc not in self.nodes:
                return {"nodes": [], "edges": []}
            keys = {inc} | {s for (t, s, d) in self.rels if t == "ASSOCIATED_WITH_INCIDENT" and d == inc}
            nodes = [{"id": k[1], "label": k[0], "props": dict(self.nodes[k])} for k in keys]
            edges = [{"source": s[1], "target": d[1], "source_label": s[0], "target_label": d[0],
                      "type": t, "props": dict(p)}
                     for (t, s, d), p in self.rels.items() if s in keys and d in keys]
            return {"nodes": nodes, "edges": edges}

    def _walk(self, service, forward, max_depth):
        with self._lock:
            adj = defaultdict(set)
            for (t, s, d) in self.rels:
                if t == "SERVICE_CALLS":
                    (adj[s[1]] if forward else adj[d[1]]).add(d[1] if forward else s[1])
            start = f"service:{service}"
            seen, frontier, out = {start}, [start], []
            for depth in range(1, max_depth + 1):
                nxt = []
                for x in frontier:
                    for y in sorted(adj[x]):
                        if y not in seen:
                            seen.add(y); nxt.append(y)
                            out.append({"service": y.split("service:", 1)[-1], "depth": depth})
                frontier = nxt
            return out

    def dependency_closure(self, service, max_depth=6):
        return self._walk(service, True, max_depth)

    def callers_closure(self, service, max_depth=6):
        return self._walk(service, False, max_depth)

    def counts(self):
        with self._lock:
            c: dict = defaultdict(int)
            for (lbl, _) in self.nodes:
                c[lbl] += 1
            r: dict = defaultdict(int)
            for (t, _, _) in self.rels:
                r[t] += 1
            return {"nodes": dict(c), "relationships": dict(r),
                    "total_nodes": len(self.nodes), "total_relationships": len(self.rels)}

    def clear(self):
        with self._lock:
            self.nodes.clear(); self.rels.clear()
