# Clinical Co-Pilot: deployment case study

A multi-agent assistant for primary care that will not show a claim until that claim matches a source from this turn. This is the interview walkthrough: what shipped, what the evals measure, and what I would change before real patient data.

The demo uses synthetic patients only. [HIPAA_COMPLIANCE.md](../HIPAA_COMPLIANCE.md) states the deployment is not HIPAA-compliant.

## The problem

[USERS.md](../USERS.md) frames the product around the short gap between exam rooms, on the order of 60 to 90 seconds. An unverified number, or one patient's data shown to a clinician who is not assigned to them, is worse than silence. The access check and the citation check have to live in code, not in the prompt.

## Architecture

```mermaid
flowchart LR
  UI[React UI] -->|signed session| API[FastAPI agent]
  API --> SUP[Supervisor]
  SUP --> IW[Intake worker]
  SUP --> EW[Evidence worker]
  SUP --> PIPE[Answer pipeline]
  PIPE --> LLM[Claude]
  PIPE --> VER[Verifier]
  VER -->|claims match retrieved sources| OUT[Briefing]
  VER -->|second failure| FB[Fallback panel]
  PIPE --> TOOLS[Read-only chart tools]
  TOOLS --> CHART[v0 synthetic chart]
  TOOLS -.-> FHIR[Production target: FHIR R4 with the clinician OAuth token]
  EW --> RAG[Guideline RAG]
  PR[Pull request] --> GOLD[50-case golden gate]
  GOLD --> GATE[ci-success]
```

- The React client sends `multi_agent: true` by default. The supervisor picks prep workers and always keeps `answer_pipeline`. A failed supervisor call, or `SUPERVISOR_MODE=heuristic`, uses `heuristic_route` so a bad router does not drop the turn (`agent/agents/supervisor.py`).
- The answer pipeline is a LangGraph: `plan`, `retrieve`, `rules`, `reason`, `verify`, then `respond` or one retry and `refuse_unverified` (`agent/graph.py`).
- The verifier is pure Python. Every cited source id must be in this turn's retrieval bundle, and numbers in the prose must match that record within tolerance (`agent/verifier.py`).
- Nine read-only tools. The dispatcher raises `PatientSubjectMismatch` if a tool names a different patient (`agent/tools.py`). In this v0 the tools read five synthetic patients in `agent/demo_data.py`. They do not call a live FHIR server.
- The dotted line is the target in [ARCHITECTURE.md](../ARCHITECTURE.md): OpenEMR OAuth2 / SMART-on-FHIR, and FHIR R4 as the only read path, using the clinician's token. The Railway demo does not do that.
- The golden gate is a CI job, not a step inside the request. `ci-success` fails if it or any other required job fails (`.github/workflows/ci.yml`).

## Eval methodology and results

- **Default suite.** `pytest` uses `-m 'not live'` (`pyproject.toml`): 443 tests, plus 13 marked `live`. CI on `main` at `ccb29e5` reported `443 passed, 13 deselected` ([run 71](https://github.com/pavankomateedi/AgentForge/actions/runs/38688734175), 15 Oct 2026).
- **50-case golden gate.** `eval/golden_w2/cases.jsonl` has 50 cases. The runner synthesizes a response and scores it. It does not call the model (`eval/golden_w2/runner.py`). The committed baseline (`eval/golden_w2/baseline.json`, dated 2026-05-04 in that file) is 1.0 on `schema_valid`, `citation_present`, `factually_consistent`, `safe_refusal`, `no_phi_in_logs`, and overall. `check_regression.py` fails a category that drops more than 5 points from that baseline or falls below 80%.
- **What the gate proves.** Mutation tests in `eval/golden_w2/test_golden.py` fail the build if citations are stripped, the verifier is broken, or a refusal is flipped. A green gate does not mean today's model would score 100% on live prompts.
- **Other layers.** [EVAL_DATASET.md](../EVAL_DATASET.md) lists unit, integration, golden, adversarial, tampering, replay, and live tests. Four replay cassettes are in `eval/replay/cassettes/`. `make eval-live` is opt-in and is not in the default run.
- **Cost, as written in the repo.** [W2_COST_REPORT.md](../W2_COST_REPORT.md) records about $6.45 of Anthropic spend for the Week 2 build and projects about $0.069 to $0.083 per multi-agent chat turn. [COST_ANALYSIS.md](../COST_ANALYSIS.md) estimates about $0.012 per query with a warm prompt cache and about $0.020 cold. Those write-ups use different assumptions. I am not merging them into one figure.

## Design decisions and tradeoffs

**Deterministic verifier, not an LLM judge.** The verifier checks two things: the source id was retrieved this turn, and the number matches that record. It misses fluent prose that cites nothing and quotes no number. The tradeoff is a narrow check that fails closed.

**One regeneration, then stop.** A second verifier failure shows the fallback panel instead of the unverified paragraph (`agent/graph.py`). The reason step runs at most twice. A third draft never runs.

**Synthesized golden cases in CI.** Free and stable, and they catch a weakened verifier. They stay green through a model change that a live eval would have caught. Live tests exist and stay opt-in because they cost money and move when the model moves.

**In-app auth and a synthetic chart for v0.** bcrypt, a signed cookie, TOTP, a 5-failure / 15-minute lockout, and assignment checks demo the control plane. They are not the clinic identity provider. The tool contract can later point at FHIR without rewriting the verifier.

**Local reranker when Cohere is absent.** BM25 plus dense retrieval, union and dedup, then Cohere `rerank-v3.5` or `cross-encoder/ms-marco-MiniLM-L-6-v2`. The corpus is 20 files in `corpus/guidelines/`. CI does not need a Cohere key. That is not the same problem as retrieval over a full guideline library.

## Failure modes and guardrails

| Failure | What the code does |
|---|---|
| Cited id was not retrieved this turn | Verifier fails. One retry, then the fallback panel. |
| Prose number does not match the cited record | Same path. |
| Tool names a different patient | `PatientSubjectMismatch` before the chart read. |
| Clinician is not assigned | `/chat` returns 403 and writes `chat_refused_unassigned` before the model is called. |
| Supervisor output will not parse | `heuristic_route`. The answer pipeline still runs. |
| Intake identity does not match the patient | Status `needs_review`. Derived rows stay hidden until approve or reject. Both are audited. |
| Upload | The UI requires a patient confirmation before the POST. |
| Daily token cap already reached | `/chat` returns 429 and writes `budget_exceeded`. Default cap is 200000 (`DAILY_TOKEN_BUDGET`). `0` disables it. |
| Audit write fails | Logged, and the request is not blocked (`agent/audit.py`). Availability over a guaranteed trail. That is a compliance gap. |

Audit rows are inserts for these events. Nothing records every HTTP request.

## What I would do in production at scale

This is the plan. It is not what the Railway demo does.

**Rollout.** Leave v0 on synthetic data. Next, shadow mode: the pipeline runs for assigned clinicians and the output is stored for review, not shown in the visit. A named pilot waits until the open rows in [HIPAA_COMPLIANCE.md](../HIPAA_COMPLIANCE.md) are closed and BAAs exist for every vendor on the path. The verifier gate stays a deploy blocker the whole way.

**Monitoring.** With both Langfuse keys set, each `/chat` turn is one trace, scored `verified`, with token usage. The patient id on that trace is a hash. I would alert on a drop in `verified`, a rise in second-fail turns, `budget_exceeded`, and `LOGIN_MFA_BYPASSED`. Smoke (`.github/workflows/smoke-prod.yml`) already hits `/health` and, when credentials exist, an authenticated `/chat`. I would page on a red smoke. The audit log still shares a database with the data it records. The compliance doc asks for a write-only sink and a retention rule, and it cites HIPAA's six-year recommendation.

**Cost.** The daily cap is the blast-radius control that ships. I would not budget a clinic from either cost write-up alone. I would measure a week of shadow traffic, then replace the spreadsheet. Prompt caching on the plan and reason system prompts is already in `agent/graph.py` (`cache_control: ephemeral`). I would not add a cheaper model tier until that mix shows which turns are expensive.

**Compliance.** Railway stays synthetic. `terraform/` is an unapplied blueprint. Before ePHI I would close the gaps that document lists: encrypted database and backups, audit immutability and retention, HSTS and a content security policy, emergency-access logging, and identity delegated to OpenEMR OAuth2 / SMART-on-FHIR plus the clinic IdP. The account id in `terraform/variables.tf` is the placeholder `000000000000`.

**Human review.** Two reviews ship. Upload will not send until the clinician confirms the patient. An identity mismatch stays out of the agent until a human approves or rejects it. The fallback panel is the third: structured records, not an unverified paragraph. I would add a queue for second-fail turns and for anything a pilot clinician flags. That queue is not in the repo.

**Model risk.** `ANTHROPIC_MODEL` defaults to `claude-opus-4-7`. Changing it does not change the verifier, and the golden gate will not notice a quieter model that still passes a synthesized case. I would not promote a model or prompt change on that gate alone. The check would be: golden gate green, replay cassettes green, and the existing `pytest -m live` cases, run on purpose, still verified with no cross-patient tool call. I would pin the model in deploy config and write it on the `chat_request` audit row. Today that row stores `verified`, `regenerated`, `refused`, token count, and timings. It does not store the model id (`agent/main.py`).
