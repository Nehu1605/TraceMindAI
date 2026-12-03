"""Verify the LLM path against YOUR real Ollama (not run in the build sandbox - no Ollama there).
  ollama serve & ollama pull qwen2.5:7b      # or any model you want to evaluate
  LLM_BASE_URL=http://localhost:11434/v1 LLM_MODEL=qwen2.5:7b python scripts/verify_ollama.py [--models a,b]
For each model it runs a real db_down incident through the real pipeline and records: reachability, latency, whether the output
survived validation, how many claims were rejected/uncertain, and what happens when the model is stopped (deterministic fallback).
Writes docs/ollama_verification.json - keep it with your test logs."""
import argparse, json, os, platform, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests.rm_helpers import S, T0, make_settings  # noqa: E402
from tests.synth import load  # noqa: E402
from tracemind.graph import MemoryGraphStore  # noqa: E402
from tracemind.llm import LLMClient  # noqa: E402
from tracemind.pipeline import Pipeline  # noqa: E402

ap = argparse.ArgumentParser(); ap.add_argument("--models", default=os.getenv("LLM_MODEL", ""))
args = ap.parse_args()
base = os.getenv("LLM_BASE_URL", "http://localhost:11434/v1")
out = {"when": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "host": platform.platform(), "base_url": base, "models": []}
probe = LLMClient(base, "", os.getenv("LLM_API_KEY", ""))
ok, detail = probe.ping(); out["reachable"], out["ping"] = ok, detail
print("reachable:", ok, detail)
models = [m for m in args.models.split(",") if m] or (probe.list_models()[:1] if ok else [])
if not models: sys.exit("no model available: pull one with `ollama pull <model>` and pass --models")
for model in models:
    llm = LLMClient(base, model, os.getenv("LLM_API_KEY", ""))
    p = Pipeline(make_settings(llm_async=False), graph=MemoryGraphStore(), llm=llm)
    load(p.store, T0, 60, 5); load(p.store, T0 + 60 * S, 10, 5, fault="db_down")
    t = time.time(); p.detect_and_investigate(T0 + 70 * S); dt = time.time() - t
    rep = p.store.get_report(p.store.list_incidents()[0]["id"])
    ex = rep["explanation"]; ai_ = rep.get("ai", {})
    row = {"model": model, "seconds_total": round(dt, 1), "source": ex["source"], "llm_status": ex.get("llm_status"), "ai_status": ai_.get("status"),
           "claims_kept": len((ex.get("explanation") or {}).get("claims", [])), "rejected": len(ex.get("rejected_claims", [])),
           "uncertain": sum(1 for c in (ex.get("explanation") or {}).get("claims", []) if c.get("uncertain")),
           "suggestions": len(rep.get("ai_suggestions", [])), "suggestions_rejected": len((ai_ or {}).get("suggestions_rejected", [])),
           "engine_verdict": rep["verdict"], "engine_root_cause": rep["root_cause_service"],
           "NOTE": "judge explanation QUALITY by reading ex['explanation']; the numbers above only show validation behaviour"}
    out["models"].append(row); print(json.dumps(row, indent=1)); print("--- explanation ---\n", json.dumps(ex.get("explanation"), indent=1)[:1500])
# fallback: unreachable endpoint must not break RCA
dead = Pipeline(make_settings(llm_async=False), graph=MemoryGraphStore(), llm=LLMClient("http://127.0.0.1:9/v1", models[0], ""))
load(dead.store, T0, 60, 5); load(dead.store, T0 + 60 * S, 10, 5, fault="db_down"); dead.detect_and_investigate(T0 + 70 * S)
r2 = dead.store.get_report(dead.store.list_incidents()[0]["id"])
out["fallback_when_model_unreachable"] = {"verdict": r2["verdict"], "explanation_source": r2["explanation"]["source"]}
print("fallback:", out["fallback_when_model_unreachable"])
open(os.path.join(os.path.dirname(__file__), "..", "docs", "ollama_verification.json"), "w").write(json.dumps(out, indent=1))
