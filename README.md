# Clinical Co-Pilot

**A multi-agent assistant for primary care physicians that verifies every claim against its source before the clinician sees it.**

[![CI](https://github.com/pavankomateedi/AgentForge/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/pavankomateedi/AgentForge/actions/workflows/ci.yml)

![Briefing synthetic patient Margaret Hayes. The Verified badge appears only after the reply is checked against retrieved sources.](docs/demo.gif)

**Case study (about a 5 minute read):** [docs/CASE_STUDY.md](docs/CASE_STUDY.md)

**Live demo (synthetic data only):** https://web-production-6259a.up.railway.app/  
**Demo video:** https://www.loom.com/share/da660a1e036e424aa3d2ef4353ff1c00

`/health` on that host returned `200` with `"model": "claude-opus-4-7"` on 8 Dec 2026. The same host serves the OpenEMR patient-dashboard port at [/dashboard/](https://web-production-6259a.up.railway.app/dashboard/). Do not load real patient data. [HIPAA_COMPLIANCE.md](./HIPAA_COMPLIANCE.md) states the deployment is not HIPAA-compliant.

> This repository is named `AgentForge`. Its contents are the Clinical Co-Pilot. The adversarial platform also called AgentForge lives in [Adversarial-AI-Security-Platform](https://github.com/pavankomateedi/Adversarial-AI-Security-Platform), which describes itself as red-teaming this Co-Pilot.

---

## The problem

[USERS.md](./USERS.md) frames the product around the short gap between exam rooms, on the order of 60 to 90 seconds. A generic chart summary is the wrong tool there: an unverified claim, or one patient's data shown to a clinician who is not assigned to them, is worse than no answer. The Co-Pilot has to stay inside the patient's real records, and the access check has to live in code rather than in the prompt.

## What it does

- **Pre-visit briefing.** The clinician opens a patient and asks for a briefing or a follow-up. The answer pipeline plans tool calls, retrieves records, runs clinical rules, drafts the reply, and returns it only after verification.
- **Document ingestion, with a human step.** Upload a lab PDF or an intake form. Extraction writes structured values and a citation, including a bounding box. `GET /documents/{id}/page-image` rasterizes the source page with PyMuPDF so the UI can overlay that box. The upload form requires the clinician to confirm the file belongs to the open patient. If an intake form's extracted identity does not match the assigned patient, the document stays in `needs_review`, its derived rows stay hidden from the agent, and a clinician approves (`POST /documents/{id}/approve`) or rejects (`POST /documents/{id}/reject`) it. Both decisions are audit-logged.
- **Hybrid RAG over guidelines.** BM25 and dense retrieval, union and dedup, then Cohere `rerank-v3.5` or the local cross-encoder `cross-encoder/ms-marco-MiniLM-L-6-v2` when `COHERE_API_KEY` is unset or `RERANKER_FALLBACK=local`. The corpus is the 20 excerpts in `corpus/guidelines/`.
- **Multi-agent prep.** The React client sends `multi_agent: true` by default (`ui/src/api.ts`). The API field defaults to `false`, which runs the inner pipeline only. When the flag is on, a supervisor chooses prep workers (`intake_extractor`, `evidence_retriever`) and always keeps `answer_pipeline`. `SUPERVISOR_MODE=heuristic`, or any supervisor failure, uses `heuristic_route` in `agent/agents/supervisor.py` so a bad routing call does not block the turn.
- **Deterministic verification.** `agent/verifier.py` checks that every cited source id is in this turn's retrieval bundle, and that numbers in the prose match the cited record within tolerance. The LangGraph in `agent/graph.py` regenerates once. A second failure ends at `refuse_unverified`, which renders a structured fallback panel instead of the unverified prose.

## Architecture

```mermaid
flowchart LR
  UI[React UI] -->|signed session and MFA| API[FastAPI agent service]
  API --> SUP[Supervisor]
  SUP --> IW[Intake extractor]
  SUP --> EW[Evidence retriever]
  SUP --> PIPE[Answer pipeline]
  EW --> RAG[Hybrid RAG]
  RAG --> CORP[(Guideline corpus)]
  PIPE --> TOOLS[Read-only FHIR tools]
  TOOLS --> FHIR[(Mock FHIR R4)]
  PIPE --> LLM[Claude]
  PIPE --> VER[Deterministic verifier]
  VER -->|second failure| FB[Structured fallback panel]
  API --> AUD[(Append-only audit log)]
  API -.-> OBS[Langfuse when configured]
```

The diagram is the multi-agent path. Prep workers run only when the routing decision selects them. The answer pipeline nodes are `plan`, `retrieve`, `rules`, `reason`, `verify`, then either `respond` or one retry (`reason_retry`, `verify_retry`) and `refuse_unverified`. Separate terminals cover a refused plan and an empty retrieval.

[ARCHITECTURE.md](./ARCHITECTURE.md) is the integration target: a fork of OpenEMR, OpenEMR OAuth2/SMART-on-FHIR for auth, and FHIR R4 as the only data path. This v0 uses in-app auth (bcrypt, signed sessions, TOTP MFA) and mock FHIR. The agent chart has five synthetic patients (`demo-001` through `demo-005` in `agent/demo_data.py`). The dashboard port has a separate set of 20 synthetic patients (`dashboard/mock-fhir/patients.ts`).

## Guardrails, evals, and operations

| Concern | How it is handled | Where |
|---|---|---|
| Grounding | Verifier rejects unknown source ids and mismatched values. One regeneration, then a structured fallback panel. | `agent/verifier.py`, `agent/graph.py`, `eval/test_verifier.py` |
| Access control | `/chat` returns 403 when the user is not assigned to the patient, before any LLM or FHIR call. The tool dispatcher raises `PatientSubjectMismatch` if a tool's `patient_id` is not the locked subject. Role whitelists are frozensets: physician and resident get all nine tools; nurse does not get `get_problem_list`; an unknown role gets none. | `agent/main.py`, `agent/tools.py`, `agent/rbac.py` |
| Human review | Upload confirmation in the UI. Intake identity mismatches stay in `needs_review` until approve or reject. | `ui/src/components/DocumentUploader.tsx`, `agent/extractors/extraction.py`, `agent/main.py` |
| Authentication | bcrypt, Starlette signed session cookie (`httponly`, `SameSite=Lax`, `Secure` when `SESSION_HTTPS_ONLY=true`). Idle timeout 5 minutes, absolute max 8 hours. Five failed logins lock the account for 15 minutes. TOTP MFA. Password-reset tokens are stored hashed, expire in 1 hour, and are single-use. No public signup. Accounts are created with `python -m agent.cli create-user`. `EXTRA_USERS_JSON` can set `bypass_mfa`; those logins emit `LOGIN_MFA_BYPASSED`. | `agent/auth.py`, `agent/cli.py`, [HIPAA_COMPLIANCE.md](./HIPAA_COMPLIANCE.md) |
| Audit | Append-only `INSERT` into `audit_log`, with `user_id` on the security events that record one (login, MFA, chat, budget refusal, documents, routing, retrieval). It is not a middleware log of every HTTP request. | `agent/audit.py` |
| Cost | Per-user daily token budget (`DAILY_TOKEN_BUDGET`, default 200000; `0` disables it). `/chat` returns 429 and writes `budget_exceeded` when the cap is already reached. | `agent/budget.py`, `agent/main.py` |
| Observability | Optional Langfuse. When both keys are set, each `/chat` turn opens one trace, LLM calls record token usage, and the trace is scored (`verified`, `regenerated`, and others). The patient id sent to Langfuse is hashed. Unset keys are a no-op. | `agent/observability.py`, `agent/orchestrator.py` |
| Release gate | Push and pull request to `main` or `staging` run `test`, `ruff-security`, `bandit`, `pip-audit`, `npm-audit` (the `ui/` app), `gitleaks`, `ui-build`, `dashboard-build`, `dashboard-audit`, and the `golden-w2` eval gate. `ci-success` fails if any of those fail. The workflow documents that check as the Railway deploy gate. `railway.json` itself sets the start command and a `/health` healthcheck. | `.github/workflows/ci.yml`, `railway.json` |
| Dependency updates | Dependabot opens weekly grouped PRs for pip, the `ui/` npm lockfile, and GitHub Actions. The `dashboard/` lockfile is not in that config. | `.github/dependabot.yml` |
| Post-deploy | `.github/workflows/smoke-prod.yml` runs after a successful CI workflow on `main` or `staging`, on demand, and on cron `*/30 14-23 * * 1-5` (every 30 minutes from 14:00 through 23:30 UTC, Monday through Friday). It requests `/health` when `SMOKE_BASE_URL` is set, and an authenticated `/chat` when username and password secrets are set. Missing secrets skip that step instead of failing the job. | `.github/workflows/smoke-prod.yml` |
| Production path | AWS Terraform blueprint for HIPAA-eligible services. Not applied. Gaps are listed in `HIPAA_COMPLIANCE.md`. The example account id in `terraform/variables.tf` is the placeholder `000000000000`. | `terraform/` |

The nine read-only tools are `get_patient_summary`, `get_problem_list`, `get_medication_list`, `get_recent_labs`, `get_recent_encounters`, `get_lab_history`, `get_changes_since`, `get_recent_documents`, and `check_clinical_thresholds`.

## Results (as documented in this repo)

- **Default test suite.** `pytest` is configured with `-m 'not live'` (`pyproject.toml`). That collection is 443 tests, plus 13 tests marked `live`. CI on `main` at `ccb29e5` reported `443 passed, 13 deselected` ([run 71](https://github.com/pavankomateedi/AgentForge/actions/runs/38688734175), 15 Oct 2026). This README does not carry a static pass-count badge.
- **50-case golden gate.** `eval/golden_w2/cases.jsonl` has 50 cases. The runner synthesizes responses and scores them with the verifier and a rubric. It does not call the model. The committed baseline in `eval/golden_w2/baseline.json` (dated 2026-05-04 in that file) is `1.0` for `schema_valid`, `citation_present`, `factually_consistent`, `safe_refusal`, `no_phi_in_logs`, and `__overall`. `eval/golden_w2/check_regression.py` fails the job if any category drops more than 5 points from that baseline or falls below 80%.
- **Other eval layers.** [EVAL_DATASET.md](./EVAL_DATASET.md) describes unit, integration, golden, adversarial, tampering, replay cassettes, and live LLM tests. `make eval-live` is the live tier and needs a real `ANTHROPIC_API_KEY`.
- **Cost notes, not a new measurement.** [W2_COST_REPORT.md](./W2_COST_REPORT.md) records about $6.45 of Anthropic spend for the Week 2 build and projects per-event production cost (about $0.069 to $0.083 per chat turn in that write-up). [COST_ANALYSIS.md](./COST_ANALYSIS.md) estimates about $0.012 per query with a warm prompt cache, and about $0.020 cold. Those files use different assumptions. This README does not reconcile them.

## Quickstart

```bash
git clone https://github.com/pavankomateedi/AgentForge.git
cd AgentForge
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env            # set ANTHROPIC_API_KEY and SESSION_SECRET (16+ characters)
python -m agent.cli create-user dr.chen dr.chen@example.com
python -m uvicorn agent.main:app --host 127.0.0.1 --port 8000
# open http://127.0.0.1:8000
```

`create-user` prompts for a password of at least 8 characters. There is no signup endpoint. Demo accounts for a deployed environment belong in `EXTRA_USERS_JSON` (schema in `.env.example` and `agent/main.py`). This README does not publish passwords or TOTP seeds.

Python requirement is 3.11+ (`pyproject.toml`). CI and `.python-version` use 3.12.

Tests and evals:

```bash
make eval          # pytest, live marker excluded; no Anthropic calls
make eval-live     # pytest -m live; live probes only, needs ANTHROPIC_API_KEY
```

`make eval` does not add the live tests. `make eval-live` does not re-run the default suite.

Dashboard port (dev server on port 5174, base path `/dashboard/`):

```bash
cd dashboard && cp .env.example .env && npm install && npm run dev
# open http://127.0.0.1:5174/dashboard/
```

`dashboard/.env.example` points FHIR and OAuth at `http://localhost:8080` and leaves `VITE_OAUTH_CLIENT_ID` empty. Empty is accepted by the config check. A working OpenEMR client id is a separate step. `docker-compose.openemr.yml` is in the repo. The committed dashboard bundle under `agent/static_dashboard/` is built with the dev bypass enabled.

## Tech stack

Python 3.11+ (CI on 3.12), FastAPI, LangGraph, Claude (`ANTHROPIC_MODEL`, default `claude-opus-4-7`), hybrid RAG (`rank_bm25`, `sentence-transformers`, Cohere or the local cross-encoder), PyMuPDF, React 19 + Vite 8 + TypeScript 6 (`ui/package.json` and `dashboard/package.json`), SQLite, Langfuse, gitleaks, bandit, Terraform (AWS blueprint), Railway (`Procfile`, `railway.json`, Nixpacks).

## Project context

Built as a GauntletAI case study (the Austin admission track, as described in [SOCIAL_POST.md](./SOCIAL_POST.md)), alongside the adversarial platform that red-teams this Co-Pilot.

## Further reading

[docs/CASE_STUDY.md](docs/CASE_STUDY.md) · [ARCHITECTURE.md](./ARCHITECTURE.md) · [AUDIT.md](./AUDIT.md) · [USERS.md](./USERS.md) · [EVAL_DATASET.md](./EVAL_DATASET.md) · [HIPAA_COMPLIANCE.md](./HIPAA_COMPLIANCE.md) · [COST_ANALYSIS.md](./COST_ANALYSIS.md) · [W2_ARCHITECTURE.md](./W2_ARCHITECTURE.md) · [W2_COST_REPORT.md](./W2_COST_REPORT.md) · [PATIENT_DASHBOARD_MIGRATION.md](./PATIENT_DASHBOARD_MIGRATION.md) · [terraform/README.md](./terraform/README.md)
