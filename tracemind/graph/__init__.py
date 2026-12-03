from .base import GraphStore, NODE_LABELS, REL_TYPES
from .memory import MemoryGraphStore
from .neo4j_store import Neo4jGraphStore

__all__ = ["GraphStore", "MemoryGraphStore", "Neo4jGraphStore", "NODE_LABELS", "REL_TYPES", "make_graph"]


def make_graph(settings):
    """Return (graph_store, info). Falls back to memory only if allowed - and says so."""
    if settings.graph_backend == "memory":
        return MemoryGraphStore(), {"backend": "memory", "fallback": False, "note": "configured memory backend"}
    g = Neo4jGraphStore(settings.neo4j_uri, settings.neo4j_user, settings.neo4j_password, settings.neo4j_database)
    ok, detail = g.ping()
    if ok:
        return g, {"backend": "neo4j", "fallback": False, "note": detail}
    if settings.graph_fallback_to_memory:
        return MemoryGraphStore(), {"backend": "memory", "fallback": True,
                                    "note": f"Neo4j unavailable ({detail}); using NON-PERSISTENT in-memory graph"}
    return g, {"backend": "neo4j", "fallback": False, "note": f"unavailable: {detail}"}
