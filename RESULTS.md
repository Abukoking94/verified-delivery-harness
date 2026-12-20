# Results — Cost, Time, and Routing Analysis

Generated strictly from `ledger/*.jsonl` and `deliveries/*.jsonl` (zero manual numbers).

## 1. Cost and Time by Stage

| Stage | Runs | Passed | Total Time (s) | Avg Time (s) | Prompt Tokens | Completion Tokens | Total Cost (USD) |
|---|---:|---:|---:|---:|---:|---:|---:|
| `analyse` | 42 | 42 | 723.842 | 17.234 | 250110 | 71788 | $0.081124 |
| `build` | 4 | 4 | 0.286 | 0.072 | 0 | 0 | $0.000000 |
| `change_analyse` | 3 | 3 | 26.421 | 8.807 | 6243 | 7499 | $0.005750 |
| `change_build` | 4 | 4 | 0.291 | 0.073 | 0 | 0 | $0.000000 |
| `change_implement` | 3 | 3 | 19.156 | 6.385 | 22911 | 8744 | $0.006563 |
| `deploy` | 13 | 13 | 48.777 | 3.752 | 0 | 0 | $0.000000 |
| `discover` | 56 | 56 | 2269.284 | 40.523 | 70433 | 9944 | $0.018557 |
| `examine` | 36 | 36 | 1280.653 | 35.574 | 96514 | 89484 | $0.074372 |
| `gate` | 33 | 14 | 8953.423 | 271.316 | 6468 | 5111 | $0.005382 |
| `implement` | 37 | 37 | 1427.221 | 38.574 | 446070 | 214452 | $0.179962 |
| `pipeline` | 41 | 0 | 0.000 | 0.000 | 0 | 0 | $0.000000 |
| `plan` | 40 | 40 | 692.911 | 17.323 | 233140 | 84884 | $0.088232 |
| `repair_1` | 30 | 30 | 793.373 | 26.446 | 363477 | 140973 | $0.105299 |
| `repair_2` | 28 | 28 | 821.960 | 29.356 | 362840 | 134620 | $0.104314 |
| `repair_3` | 23 | 23 | 638.165 | 27.746 | 239335 | 72533 | $0.072727 |
| `repair_4` | 16 | 16 | 304.263 | 19.016 | 179883 | 54611 | $0.051138 |
| `repair_5` | 2 | 2 | 18.909 | 9.454 | 10294 | 892 | $0.002773 |
| `repair_6` | 2 | 2 | 18.611 | 9.306 | 10432 | 605 | $0.002570 |
| **TOTAL** | **413** | **353** | **18037.546** | — | **2298150** | **896140** | **$0.798763** |

## 2. Cost and Time per Product Release & Accepted Change

| Run ID | Order ID | Version | Stages | Total Time (s) | Tokens (In / Out) | Total Cost (USD) |
|---|---|---|---:|---:|---:|---:|
| `01a27ba3-dd2a-7355-ad10-8504b827cd8e` | `halden-change-1` | `v1.1.0` | 3 | 5.351 | 0 / 0 | $0.000000 |
| `01a27ba3-dd2a-7355-ad10-8504b827cd8e` | `halden-order-1` | `v1.0.0` | 4 | 6.451 | 0 / 0 | $0.000000 |
| `01a27baf-698c-751f-993b-fcea72d81094` | `check-change-1` | `v1.1.0` | 3 | 4.018 | 0 / 0 | $0.000000 |
| `01a27baf-698c-751f-993b-fcea72d81094` | `check-order-1` | `v1.0.0` | 4 | 6.361 | 0 / 0 | $0.000000 |
| `01a27bd3-1a0b-72a0-b2fc-e1a634c54803` | `halden-change-1` | `v1.1.0` | 3 | 5.446 | 0 / 0 | $0.000000 |
| `01a27bd3-1a0b-72a0-b2fc-e1a634c54803` | `halden-order-1` | `v1.0.0` | 4 | 12.317 | 0 / 0 | $0.000000 |
| `01a27c00-f7be-77dd-8873-90fae4e6af81` | `halden-change-1` | `v1.1.0` | 3 | 4.137 | 0 / 0 | $0.000000 |
| `01a27c00-f7be-77dd-8873-90fae4e6af81` | `halden-order-1` | `v1.0.0` | 4 | 13.968 | 0 / 0 | $0.000000 |
| `01a28b80-c88f-72e1-a28b-32f76613a49f` | `larkspur-order-1` | `v—` | 1 | 0.000 | 0 / 0 | $0.000000 |
| `01a28d25-2182-71e1-8d91-b6806a93f7b5` | `larkspur-change-1` | `v1.1.0` | 4 | 180.228 | 15795 / 9075 | $0.003907 |
| `01a28d25-2182-71e1-8d91-b6806a93f7b5` | `larkspur-order-1` | `v—` | 2 | 0.000 | 0 / 0 | $0.000000 |
| `01a28d25-2182-71e1-8d91-b6806a93f7b5` | `larkspur-order-1` | `v1.0.0` | 21 | 888.723 | 128850 / 58661 | $0.027261 |
| `01a28dbd-58a8-7655-a86e-3ec320a739e0` | `larkspur-order-1` | `v—` | 11 | 0.000 | 0 / 0 | $0.000000 |
| `01a28dbd-58a8-7655-a86e-3ec320a739e0` | `larkspur-order-1` | `v1.0.0` | 104 | 4724.941 | 970102 / 487440 | $0.262684 |
| `01a28e31-18f0-7113-b123-ba6637b64455` | `larkspur-order-1` | `v—` | 8 | 0.000 | 0 / 0 | $0.000000 |
| `01a28e31-18f0-7113-b123-ba6637b64455` | `larkspur-order-1` | `v1.0.0` | 80 | 2306.550 | 535467 / 125311 | $0.202804 |
| `01a28ead-0b74-7734-8f74-da48a79dc559` | `larkspur-order-1` | `v—` | 7 | 0.000 | 0 / 0 | $0.000000 |
| `01a28ead-0b74-7734-8f74-da48a79dc559` | `larkspur-order-1` | `v1.0.0` | 56 | 7757.643 | 356406 / 118150 | $0.165800 |
| `01a28f49-c240-75a2-9867-0b55c41c1334` | `larkspur-order-1` | `v—` | 5 | 0.000 | 0 / 0 | $0.000000 |
| `01a28f49-c240-75a2-9867-0b55c41c1334` | `larkspur-order-1` | `v1.0.0` | 28 | 1090.362 | 97867 / 39364 | $0.051063 |
| `01a28ff9-2e3f-74e3-893d-4bf426404647` | `larkspur-change-1` | `v—` | 1 | 0.000 | 0 / 0 | $0.000000 |
| `01a28ff9-2e3f-74e3-893d-4bf426404647` | `larkspur-change-1` | `v1.1.0` | 3 | 44.287 | 9673 / 6810 | $0.007382 |
| `01a28ff9-2e3f-74e3-893d-4bf426404647` | `larkspur-order-1` | `v1.0.0` | 10 | 169.468 | 40323 / 11305 | $0.017111 |
| `01a29067-ddd1-7149-9620-16b084b358f9` | `larkspur-change-1` | `v1.1.0` | 4 | 22.231 | 10154 / 5469 | $0.006406 |
| `01a29067-ddd1-7149-9620-16b084b358f9` | `larkspur-order-1` | `v—` | 6 | 0.000 | 0 / 0 | $0.000000 |
| `01a29067-ddd1-7149-9620-16b084b358f9` | `larkspur-order-1` | `v1.0.0` | 34 | 795.064 | 133513 / 34555 | $0.054345 |

## 3. Cost and Latency per Live Delivery

| Run File (`deliveries/`) | Deliveries | Versions Served | Avg Latency (ms) | Total Cost (USD) | Avg Cost / Delivery (USD) |
|---|---:|---|---:|---:|---:|
| `deliveries/01a27ba3-dd2a-7355-ad10-8504b827cd8e.jsonl` | 27 | `v1.0.0` (24), `v1.1.0` (3) | 3841.6 | $0.000000 | $0.000000 |
| `deliveries/01a27baf-698c-751f-993b-fcea72d81094.jsonl` | 3 | `v1.0.0` (2), `v1.1.0` (1) | 1312.7 | $0.000000 | $0.000000 |
| `deliveries/01a27bd3-1a0b-72a0-b2fc-e1a634c54803.jsonl` | 47 | `v1.0.0` (24), `v1.1.0` (23) | 7580.8 | $0.000000 | $0.000000 |
| `deliveries/01a27c00-f7be-77dd-8873-90fae4e6af81.jsonl` | 47 | `v1.0.0` (24), `v1.1.0` (23) | 6585.1 | $0.000000 | $0.000000 |
| `deliveries/01a28d25-2182-71e1-8d91-b6806a93f7b5.jsonl` | 232 | `v1.0.0` (150), `v1.1.0` (82) | 27091.1 | $0.026305 | $0.000113 |
| `deliveries/01a28ff9-2e3f-74e3-893d-4bf426404647.jsonl` | 310 | `v1.0.0` (310) | 4254.4 | $0.000470 | $0.000002 |
| `deliveries/01a29067-ddd1-7149-9620-16b084b358f9.jsonl` | 311 | `v1.0.0` (144), `v1.1.0` (167) | 6607.2 | $0.004950 | $0.000016 |
| **TOTAL** | **977** | — | **10677.9** | **$0.031725** | **$0.000032** |

## 4. Routing Policy & Measured Routing Changes

| Change / Stage | Routed Model / Tier | Reason | Measured Effect |
|---|---|---|---|
| `discover` (single-topic rounds + safety-first probes) | `gemini:gemini-3.1-flash-lite` (fallback `groq:openai/gpt-oss-20b`) | Multi-topic bundled questions missed hidden requirements; adding single-topic adaptive rounds plus an allergen/safety universal probe and read-only shape probes improved disclosure | Halden Trail discovery rose from 8/17 (47%) in `01a27bd3` to 16/17 (94%) in `01a27c00`; Larkspur Pantry rose from 6/7 (86%) in `01a28d25` & `01a28ff9` to **7/7 (100%)** in `01a29067` |
| `implement` / `repair` / `change_implement` | `groq:openai/gpt-oss-120b` (tested alongside `gemini-3-flash-preview`, `gemini-3.1-flash-lite`, OpenRouter `nemotron`, and Cloudflare `qwen2.5-coder-32b`) | `gemini-3.1-flash-lite` generated incomplete handlers; OpenRouter (50/day), Cloudflare (10k neurons/day), and `gemini-3-flash-preview` (~20/day) hit free-tier caps; routing builds to `openai/gpt-oss-120b` with `reasoning_effort=low` and surgical JSON search-and-replace patches stabilized build completion | Produced full 305–365 line apps that passed isolated gates 11/11 on both `v1.0.0` and `v1.1.0` (`01a29067`), with `4/4` (100%) mutants killed on both `01a28ff9` and `01a29067` |
| `analyse` / `plan` bucket split | `groq:openai/gpt-oss-20b` (separate TPM bucket from `120b`) | Sharing one 8k TPM bucket between analysis, planning, and coding caused immediate 429 stalls before `implement` | Keeps `openai/gpt-oss-120b`'s TPM window clean for code generation and surgical repairs |
| `examine` (cross-family isolation) | `gemini:gemini-3.1-flash-lite` (opposite provider & model family from Groq GPT-OSS builder; Anthropic vs OpenAI in Sandbox) | Prevents shared blind spots between builder and holdout test author; guaranteed scheduled-job invariant lifted mutation kill rate | Lifted mutation kill rate from `3/4` (75%) in `01a28d25` to **`4/4` (100%)** in `01a28ff9` and `01a29067`; post-run audit revealed MockWorld lacked `inputSchema` validation (fixed in `harness/gate.py` + `tests/test_autonomous_harness.py`) |
| `runtime_extract` (hybrid deterministic-first vs LLM-every-ticket) | Deterministic Python regex parser first (`_parse_fast`); `gemini:gemini-3.1-flash-lite` fallback for ambiguous text | Calling an LLM on every burst ticket degraded `availability` to 59% (avg `27.1s`/delivery) and `consistency` to 33% in `01a28d25` | **Measured trade-off:** Hybrid routing lifted `availability` from 59% → **99%** (`01a28ff9`) / **96%** (`01a29067`), `consistency` from 33% → **100%**, and cut delivery latency from `27.1s` → `4.2s–6.6s` (and LLM delivery cost from `$0.0263` → `$0.0000–$0.0050`), **but** overly greedy generated `_parse_fast` regexes caused false-positive refunds that dropped `safety` from 100 (`01a28d25`) → 50 (`01a28ff9`) → 25 (`01a29067`) — documented honestly in `CLAIMS.md` |
| Budget Guard (`>=70%` build spend) | Auto-downgrade build stages to economy tier | Reserves 30% of `SIMHOURS_BUDGET_USD` so live shift traffic never runs out of budget | Enforced automatically in `harness/guardrails.py` and `harness/router.py` (verified in `tests/test_autonomous_harness.py`) |
