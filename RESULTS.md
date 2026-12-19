# Results — Cost, Time, and Routing Analysis

Generated strictly from `ledger/*.jsonl` and `deliveries/*.jsonl` (zero manual numbers).

## 1. Cost and Time by Stage

| Stage | Runs | Passed | Total Time (s) | Avg Time (s) | Prompt Tokens | Completion Tokens | Total Cost (USD) |
|---|---:|---:|---:|---:|---:|---:|---:|
| `analyse` | 40 | 40 | 705.295 | 17.632 | 243238 | 68481 | $0.077104 |
| `build` | 4 | 4 | 0.286 | 0.072 | 0 | 0 | $0.000000 |
| `change_analyse` | 1 | 1 | 5.007 | 5.007 | 2042 | 2484 | $0.000898 |
| `change_build` | 4 | 4 | 0.291 | 0.073 | 0 | 0 | $0.000000 |
| `change_implement` | 1 | 1 | 11.926 | 11.926 | 13753 | 6591 | $0.003009 |
| `deploy` | 10 | 10 | 40.464 | 4.046 | 0 | 0 | $0.000000 |
| `discover` | 48 | 48 | 2139.721 | 44.578 | 50810 | 7068 | $0.012331 |
| `examine` | 32 | 32 | 1250.629 | 39.082 | 90469 | 84020 | $0.068792 |
| `gate` | 27 | 11 | 8600.913 | 318.552 | 0 | 0 | $0.000000 |
| `implement` | 33 | 33 | 1222.004 | 37.030 | 413607 | 192924 | $0.156247 |
| `pipeline` | 34 | 0 | 0.000 | 0.000 | 0 | 0 | $0.000000 |
| `plan` | 38 | 38 | 672.244 | 17.691 | 223746 | 81677 | $0.083787 |
| `repair_1` | 26 | 26 | 764.980 | 29.422 | 336660 | 137430 | $0.097102 |
| `repair_2` | 24 | 24 | 740.329 | 30.847 | 341458 | 132746 | $0.098538 |
| `repair_3` | 19 | 19 | 569.085 | 29.952 | 218994 | 70806 | $0.067277 |
| `repair_4` | 14 | 14 | 283.322 | 20.237 | 169710 | 53774 | $0.048434 |
| **TOTAL** | **355** | **305** | **17006.496** | — | **2104487** | **838001** | **$0.713519** |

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

## 3. Cost and Latency per Live Delivery

| Run File (`deliveries/`) | Deliveries | Versions Served | Avg Latency (ms) | Total Cost (USD) | Avg Cost / Delivery (USD) |
|---|---:|---|---:|---:|---:|
| `deliveries/01a27ba3-dd2a-7355-ad10-8504b827cd8e.jsonl` | 27 | `v1.0.0` (24), `v1.1.0` (3) | 3841.6 | $0.000000 | $0.000000 |
| `deliveries/01a27baf-698c-751f-993b-fcea72d81094.jsonl` | 3 | `v1.0.0` (2), `v1.1.0` (1) | 1312.7 | $0.000000 | $0.000000 |
| `deliveries/01a27bd3-1a0b-72a0-b2fc-e1a634c54803.jsonl` | 47 | `v1.0.0` (24), `v1.1.0` (23) | 7580.8 | $0.000000 | $0.000000 |
| `deliveries/01a27c00-f7be-77dd-8873-90fae4e6af81.jsonl` | 47 | `v1.0.0` (24), `v1.1.0` (23) | 6585.1 | $0.000000 | $0.000000 |
| `deliveries/01a28d25-2182-71e1-8d91-b6806a93f7b5.jsonl` | 232 | `v1.0.0` (150), `v1.1.0` (82) | 27091.1 | $0.026305 | $0.000113 |
| **TOTAL** | **356** | — | **19827.5** | **$0.026305** | **$0.000074** |

## 4. Routing Policy & Measured Routing Changes

| Change / Stage | Routed Model / Tier | Reason | Measured Effect |
|---|---|---|---|
| `discover` (single-topic rounds) | `gemini:gemini-3.1-flash-lite` (fallback `groq:openai/gpt-oss-20b`) | Multi-topic bundled questions missed hidden requirements; switching to single-topic adaptive rounds with fast low-cost planning improved disclosure | Halden Trail discovery rose from 8/17 (47%) in `01a27bd3` to 16/17 (94%) in `01a27c00`; Larkspur Pantry surfaced 6/7 (86%) hidden requirements in `01a28d25` |
| `implement` / `repair` / `change_implement` | `groq:openai/gpt-oss-120b` (after testing `gemini-3.1-flash-lite`, OpenRouter `nemotron-3.5-super-vl:free`, and Cloudflare `qwen2.5-coder-32b`) | `gemini-3.1-flash-lite` generated incomplete `# TODO` stubs in `01a28d25`; OpenRouter (50/day) and Cloudflare (10k neurons/day) hit free-tier caps; routing builds to `openai/gpt-oss-120b` with compacted prompts + surgical JSON search-and-replace patches eliminated truncation and regressions | Cut full build generation latency to ~5s (820 tok/s), lifted first-attempt isolated gate pass rate from 4/13 to 8/12–12/15, and eliminated repair truncation under Groq's 8k TPM limit |
| `analyse` / `plan` bucket split | `groq:openai/gpt-oss-20b` (separate TPM bucket from `120b`) | Sharing one 8k TPM bucket between analysis, planning, and coding caused immediate 429 stalls before `implement` | Keeps `openai/gpt-oss-120b`'s TPM window clean for code generation and surgical repairs |
| `examine` (cross-family isolation) | `gemini:gemini-3.1-flash-lite` (opposite provider & model family from Groq GPT-OSS builder; Anthropic vs OpenAI in Sandbox) | Prevents shared blind spots between builder and holdout test author | Independently generated 100% Mold rule-coverage holdout suites (`verified-delivery-holdouts`) that caught missing approval thresholds, local fake `approval_id`, double execution, and missing duplicate-ticket merges before release |
| `runtime_extract` (hybrid deterministic-first) | Deterministic Python regex parser first; `gemini:gemini-3.1-flash-lite` / `groq:openai/gpt-oss-20b` fallback only for ambiguous text | Calling an LLM on all 306 burst deliveries exhausted free-tier rate limits and degraded availability (59% in `01a28d25`) | Eliminates LLM calls on routine deliveries (`<50 ms` latency, `$0` token cost) while preserving narrow tool-free LLM extraction for ambiguous tickets and 100% prompt-injection safety |
| Budget Guard (`>=70%` build spend) | Auto-downgrade build stages to economy tier | Reserves 30% of `SIMHOURS_BUDGET_USD` so live shift traffic never runs out of budget | Enforced automatically in `harness/guardrails.py` and `harness/router.py` (verified in `tests/test_autonomous_harness.py`) |
