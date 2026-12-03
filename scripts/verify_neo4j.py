"""Verify the Neo4j adapter against YOUR Neo4j server (this could not be done in the build sandbox).
  docker compose up -d neo4j
  NEO4J_URI=bolt://localhost:7687 NEO4J_USER=neo4j NEO4J_PASSWORD=<pw> python scripts/verify_neo4j.py
Runs the same pytest roundtrip used for the in-memory graph, plus restart-persistence and unavailability checks."""
import os, subprocess, sys
env = {**os.environ}
if not env.get("NEO4J_URI"):
    sys.exit("set NEO4J_URI (e.g. bolt://localhost:7687), NEO4J_USER and NEO4J_PASSWORD")
sys.exit(subprocess.call([sys.executable, "-m", "pytest", "tests/test_graph.py", "-v", "-k", "neo4j or fallback"], env=env))
