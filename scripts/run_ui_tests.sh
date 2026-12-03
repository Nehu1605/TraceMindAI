#!/usr/bin/env bash
# Browser-DOM (jsdom) UI tests against a live backend. Needs node >= 18. Uses simulated seed data.
set -euo pipefail
cd "$(dirname "$0")/.."
TMP=$(mktemp -d); trap 'kill ${SP:-0} 2>/dev/null || true; rm -rf "$TMP"' EXIT
(cd "$TMP" && npm init -y >/dev/null && npm install jsdom >/dev/null 2>&1)
cp tests/ui/ui.test.js "$TMP/"
run() {  # db mode port
  DB_PATH=$1 GRAPH_BACKEND=memory DETECTOR_INTERVAL_S=0 PORT=$3 python -m tracemind.app >"$TMP/srv$3.log" 2>&1 & SP=$!
  sleep 3
  if [ "$2" = seeded ]; then
    ID=$(curl -s localhost:$3/api/incidents | python -c "import sys,json;print(json.load(sys.stdin)['items'][0]['id'])")
    curl -s -X POST localhost:$3/api/incidents/$ID/investigate >/dev/null   # rebuild the in-memory graph in this process
  fi
  (cd "$TMP" && BASE=http://127.0.0.1:$3 MODE=$2 node ui.test.js 2>&1 | grep -v "Could not\|not implemented") || RC=1
  kill $SP; wait $SP 2>/dev/null || true
}
RC=0
python scripts/seed_simulated.py --db "$TMP/seeded.db" --fault db_down >/dev/null
echo "--- seeded database"; run "$TMP/seeded.db" seeded 8021
echo "--- empty database";  run "$TMP/empty.db" empty 8022
exit ${RC}
