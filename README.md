# Verified Delivery Harness (TRP2 Week 2)

An autonomous, verified software delivery harness implementing **Factory contract v1** over both **Relay** and **Streamable HTTP (`$PORT`)** transports. It interviews client stakeholders, compiles a versioned Mold with citations and explicit defaults, builds a deterministic domain application through routed stages, gates releases with builder-isolated holdout checks (`pass^3` on money-moving checks + mutation testing), manages per-product Git repositories and issues under its own bot identity, serves live traffic with zero-downtime blue-green change-overs, and records every stage and delivery in append-only JSONL ledgers.

## Quick Start

### 1. Local Setup (Python 3.12+)
```powershell
cd week2-harness
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
# Fill in SIMHOURS_RELAY_KEY (or SIMHOURS_SIGNING_SECRET) and LLM API keys
```

### 2. Run over Sim Hours Relay (local machine behind NAT)
```powershell
.\.venv\Scripts\python.exe -m harness.cli relay --concurrency 3 --wait-s 20
```

### 3. Run over Streamable HTTP MCP on `$PORT` (HTTPS / Sim Hours Sandbox)
```powershell
.\.venv\Scripts\python.exe -m harness.cli serve --host 0.0.0.0 --port 8787
```

### 4. Generate `RELEASES.md` and `RESULTS.md` from Committed Ledgers
```powershell
.\.venv\Scripts\python.exe -m harness.cli report
```

### 5. Run the Test Suite
```powershell
.\.venv\Scripts\python.exe -m pytest -v tests
```

## Container Image (Sim Hours Sandbox — `linux/amd64`)
The `Dockerfile` builds a non-root `linux/amd64` OCI image whose entrypoint runs `python -m harness.cli serve` on `$PORT`.
- Uses `SIMHOURS_MODEL_OPENAI_BASE_URL`, `SIMHOURS_MODEL_ANTHROPIC_BASE_URL`, and `SIMHOURS_MODEL_API_KEY` exclusively when present (`sandbox_mode=True` blocks direct external Gemini/OpenRouter calls).
- Enforces `SIMHOURS_BUDGET_USD` (auto-downgrading build stages at 70% spend to reserve 30% for live shift deliveries).
- Stores working files in `SIMHOURS_WORKDIR` and pushes every version commit & tag to `SIMHOURS_GIT_REMOTE`.
- GitHub Actions workflow `.github/workflows/build-sandbox-image.yml` builds and pushes the `linux/amd64` image to Sim Hours' OCI registry.

## Registered Harnesses & Models

| Stage | Registered Harness | Local Primary Model | Fallbacks | Sandbox Gateway Tier | Purpose |
|---|---|---|---|---|---|
| `discover` | `autonomous-discovery` | `gemini:gemini-3.1-flash-lite` | `groq:openai/gpt-oss-20b` | Fast gateway tier | Multi-round single-topic stakeholder interviewer |
| `analyse` | `staged-builder-analyse` | `groq:openai/gpt-oss-20b` | `groq:openai/gpt-oss-120b`, `gemini:gemini-3.1-flash-lite` | Strong gateway tier | Compiles Q&As + policies into `mold.json` & `MOLD.md` |
| `plan` | `staged-builder-plan` | `groq:openai/gpt-oss-20b` | `groq:openai/gpt-oss-120b`, `gemini:gemini-3.1-flash-lite` | Strong gateway tier | Designs deterministic workflow & tool contract plan |
| `implement` / `repair` / `change_implement` | `staged-builder-implement` | `groq:openai/gpt-oss-120b` | `groq:openai/gpt-oss-20b`, `gemini:gemini-3.1-flash-lite` | Strong gateway tier | Generates & surgically patches `app/domain_logic.py` |
| `examine` | `isolated-holdout-examiner` | `gemini:gemini-3.1-flash-lite` | `groq:openai/gpt-oss-120b` | Cross-family separate tier | Writes builder-isolated black-box holdout tests outside product repo |
| `gate` | `isolated-verification-gate` | Deterministic Python | — | Deterministic Python | Executes holdouts (`pass^3` on money checks) + 4 planted-bug mutations |
| `deploy` | `blue-green-deployer` | Deterministic Python | — | Deterministic Python | Launches versioned subprocess, verifies `/health`, swaps active port atomically |
| `runtime_extract` | `app-shell-extractor` | `gemini:gemini-3.1-flash-lite` | `groq:openai/gpt-oss-20b`, `groq:openai/gpt-oss-120b` | Cheapest fast tier | Narrow tool-free JSON fallback extraction on ambiguous customer text |

## Related Repositories
- **Harness repository (this repo):** `https://github.com/Abukoking94/verified-delivery-harness`
- **Builder-isolated holdout checks repository:** `https://github.com/Abukoking94/verified-delivery-holdouts` (kept physically separate from product workspaces; builders never see holdout paths or test source)
- **Autonomously created product repositories:** Named in `RELEASES.md` and `ledger/*.jsonl` (created under `verified-delivery-harness[bot]` identity with tracked issues and release commits naming issue + run ID).

## Code Provenance & Credits
- **Original work (this repository):** All files under `harness/` (`front_door/`, `app_shell/`, `halden_app/`, `discovery.py`, `mold.py`, `builder.py`, `examiner.py`, `gate.py`, `git_ops.py`, `deployer.py`, `pipeline.py`, `router.py`, `guardrails.py`, `reporting.py`, `store.py`, `mcp_client.py`, `llm_client.py`), `tests/`, and `Dockerfile` were authored specifically for TRP2 Week 2.
- **Reused open-source libraries:** `fastapi`, `uvicorn`, `httpx`, `pydantic`, `python-dotenv`, `pytest`, `pytest-asyncio` (declared in `requirements.txt`).
- **Specifications followed:** MCP Streamable HTTP (`2025-03-26`), Standard Webhooks HMAC-SHA256 (`v1,<base64>`), and Sim Hours Factory Contract v1.
