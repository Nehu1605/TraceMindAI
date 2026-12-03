# Using Ollama (local open-weight LLM) with TraceMind

1. Install Ollama: https://ollama.com  - then pull a model that follows JSON instructions well, e.g.
   `ollama pull llama3.1` (8B) or `ollama pull qwen2.5:7b`. Bigger models give better explanations.
2. Start TraceMind (defaults already point at Ollama's OpenAI-compatible API `http://localhost:11434/v1`):
   ```bash
   python -m tracemind.app            # model auto-detected; or: LLM_MODEL=llama3.1 python -m tracemind.app
   ```
3. Open **System & AI**: you should see the endpoint reachable and your models. Pick one with *Use this model*.

## What the model does (and cannot do)
| Feature | Where | Safeguard |
|---|---|---|
| RCA explanation (what happened, root cause, confidence, sequence) | Incident → RCA report | Gets only graph-retrieved evidence; claims citing unknown evidence ids are **rejected**; overconfident wording is corrected when the engine verdict is *inconclusive*; falls back to a deterministic template |
| **Solution suggestions** (title, steps, risk) | Incident → RCA → recommendations (badge *AI-SUGGESTED*) | Every suggestion must cite valid evidence ids or it is dropped; never executable; always requires human approval; runbook steps from rules are shown even with no model |
| **Churn insights** & retention/engineering actions | Churn & predictions → *AI insights* | Only customers present in the data are kept |
| Plain-language **live summary** | Live now → *Summarise with AI* | Built only from the on-screen numbers; labelled AI-generated |

Analysis runs **in the background** (`LLM_ASYNC=true`, default): the evidence-based report appears instantly and the AI parts fill in
when the model finishes (the page shows progress). Local CPU models can take 30-120 s; raise `LLM_TIMEOUT_S` if needed.

Config: `LLM_BASE_URL`, `LLM_MODEL` (empty = auto-detect), `LLM_API_KEY`, `LLM_TIMEOUT_S`, `LLM_ASYNC`, `LLM_JSON_MODE`.
Any OpenAI-compatible server works (vLLM, llama.cpp server, LM Studio, hosted APIs).

## Honest notes
* The model **explains** evidence; it does not decide the verdict. The verdict, ranking and evidence strength come from the engine.
* Small models sometimes return malformed JSON: TraceMind then shows the deterministic explanation and says why.
* "Churn prediction" here = an *experience-based churn-risk indicator* from real request traces (not a trained model; it has no
  billing/engagement data). The LLM only narrates it.
