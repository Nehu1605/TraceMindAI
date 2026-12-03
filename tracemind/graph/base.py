"""Graph store interface + schema constants."""
from __future__ import annotations
import json
from abc import ABC, abstractmethod
from typing import Any

NODE_LABELS = ("Service", "Incident", "Trace", "Span", "LogEvent", "Anomaly", "Deployment", "Commit", "Error")
REL_TYPES = ("SERVICE_CALLS", "DEPENDS_ON", "PRODUCED_SPAN", "HAS_SPAN", "CHILD_OF", "GENERATED_LOG",
             "EXPERIENCED_ERROR", "DETECTED_ANOMALY", "DEPLOYED_CHANGE", "INCLUDES_COMMIT",
             "OCCURRED_BEFORE", "ASSOCIATED_WITH_INCIDENT")


def clean_props(props: dict) -> dict:
    """Neo4j properties must be primitives (or homogeneous lists); nested data becomes JSON text."""
    out: dict[str, Any] = {}
    for k, v in (props or {}).items():
        if v is None:
            continue
        if isinstance(v, (str, int, float, bool)):
            out[k] = v
        else:
            out[k] = json.dumps(v, default=str)
    return out


class GraphStore(ABC):
    name = "abstract"

    @abstractmethod
    def ping(self) -> tuple[bool, str]: ...

    @abstractmethod
    def merge_node(self, label: str, node_id: str, props: dict) -> None: ...

    @abstractmethod
    def merge_rel(self, rel: str, src: tuple[str, str], dst: tuple[str, str], props: dict | None = None) -> None: ...

    @abstractmethod
    def incident_subgraph(self, incident_id: str) -> dict: ...

    @abstractmethod
    def dependency_closure(self, service: str, max_depth: int = 6) -> list[dict]:
        """Services reachable by following SERVICE_CALLS (the callees = potential upstream causes)."""

    @abstractmethod
    def callers_closure(self, service: str, max_depth: int = 6) -> list[dict]:
        """Services that (transitively) call `service` (= who is impacted by it)."""

    @abstractmethod
    def counts(self) -> dict: ...

    def close(self) -> None: ...

    def clear(self) -> None: ...

    @staticmethod
    def check(label: str | None = None, rel: str | None = None):
        if label is not None and label not in NODE_LABELS:
            raise ValueError(f"unknown node label {label!r}")
        if rel is not None and rel not in REL_TYPES:
            raise ValueError(f"unknown relationship type {rel!r}")
