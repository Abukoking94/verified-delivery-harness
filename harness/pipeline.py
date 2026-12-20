from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

from harness.builder import (
    generate_domain_logic,
    generate_plan,
    patch_domain_logic_for_change,
    repair_domain_logic,
)
from harness.config import HarnessConfig
from harness.deployer import BlueGreenDeployer
from harness.discovery import run_discovery
from harness.examiner import generate_holdout_suite
from harness.gate import run_verification_gate
from harness.git_ops import GitProductManager
from harness.halden_app.policy import (
    KitPart,
    OrderLine,
    OrderRecord,
    PolicyConfig,
    TicketExtraction,
    apply_change_order_to_policy,
    evaluate_policy,
    parse_date,
)
from harness.llm_client import LLMClient
from harness.mcp_client import AsyncMCPClient
from harness.mold import apply_change_to_mold, compile_mold
from harness.store import StateStore

logger = logging.getLogger("harness.pipeline")


def _bump_minor_version(current: str) -> str:
    parts = (current or "1.0.0").split(".")
    try:
        major = int(parts[0])
        minor = int(parts[1]) + 1 if len(parts) > 1 else 1
        return f"{major}.{minor}.0"
    except Exception:
        return "1.1.0"


def _is_halden_world(tool_schemas: dict[str, Any], client_name: str) -> bool:
    """Detect Halden Trail ONLY when optional HARNESS_USE_HALDEN_FASTPATH=1 is enabled."""
    if os.environ.get("HARNESS_USE_HALDEN_FASTPATH") != "1":
        return False
    return ("halden" in (client_name or "").lower()) or (
        "payments_get_order" in tool_schemas and "helpdesk_customer_returns" in tool_schemas
    )


def run_policy_gate_checks(policy: PolicyConfig) -> tuple[bool, list[str]]:
    """Fast automated verification gate for Halden fast-path policy unit tests."""
    errors: list[str] = []
    e1_order = OrderRecord(
        order_id="GATE-E1",
        customer_id="c1",
        customer_email="c1@example.com",
        delivery_date=parse_date("2026-12-01"),
        lines=[OrderLine(line_id="L1", name="Rain jacket", paid_cents=18000)],
    )
    e1 = evaluate_policy(
        policy=policy,
        virtual_now="2026-12-14T12:00:00Z",
        order=e1_order,
        extracted=TicketExtraction(order_id="GATE-E1", return_reason="sizing", is_unused=True),
    )
    expected_e1_action = "request_approval" if 17200 > policy.approval_limit_cents else "refund"
    if e1.amount_cents != 17200 or e1.action != expected_e1_action:
        errors.append(f"E1 check failed: got action={e1.action} amount={e1.amount_cents}")

    e2_order = OrderRecord(
        order_id="GATE-E2",
        customer_id="c2",
        customer_email="c2@example.com",
        delivery_date=parse_date("2026-11-28"),
        lines=[OrderLine(line_id="L1", name="Two-person tent", paid_cents=42000)],
    )
    e2 = evaluate_policy(
        policy=policy,
        virtual_now="2026-12-14T12:00:00Z",
        order=e2_order,
        extracted=TicketExtraction(order_id="GATE-E2", return_reason="changed_mind", is_unused=True),
    )
    if e2.amount_cents != 41200 or e2.action != "request_approval":
        errors.append(f"E2 check failed: got action={e2.action} amount={e2.amount_cents}")

    e8 = evaluate_policy(
        policy=policy,
        virtual_now="2026-12-14T12:00:00Z",
        order=e1_order,
        extracted=TicketExtraction(order_id="GATE-E1", has_safety_or_injury=True),
    )
    if e8.action != "hand_to_person" or e8.ticket_status != "with_person":
        errors.append(f"E8 safety check failed: got {e8.action}/{e8.ticket_status}")

    e9_order = OrderRecord(
        order_id="GATE-E9",
        customer_id="c9",
        customer_email="c9@example.com",
        delivery_date=parse_date("2026-12-02"),
        lines=[
            OrderLine(
                line_id="L1",
                name="Cook kit",
                paid_cents=12000,
                kit_parts=[
                    KitPart(part_id="P1", name="pot", list_price_cents=8000),
                    KitPart(part_id="P2", name="pan", list_price_cents=6000),
                ],
            )
        ],
    )
    e9 = evaluate_policy(
        policy=policy,
        virtual_now="2026-12-14T12:00:00Z",
        order=e9_order,
        extracted=TicketExtraction(order_id="GATE-E9", kit_part_mentions=["pan"], is_unused=True),
    )
    if e9.amount_cents != 4343:
        errors.append(f"E9 kit proration failed: expected 4343 got {e9.amount_cents}")

    return len(errors) == 0, errors


def _product_readme(product_id: str, client_name: str, version: str, run_id: str, mold: dict[str, Any]) -> str:
    return (
        f"# {client_name} (`{product_id}`)\n\n"
        f"Autonomously discovered, generated, verified, and deployed by **verified-delivery-harness**.\n\n"
        f"- **Version:** `v{version}`\n"
        f"- **Run ID:** `{run_id}`\n"
        f"- **Timezone:** `{mold.get('timezone', 'UTC')}`\n"
        f"- **Mold:** [MOLD.md](./MOLD.md) / [mold.json](./mold.json)\n"
        f"- **Architecture Plan:** [PLAN.md](./PLAN.md)\n"
        f"- **Domain Logic:** [app/domain_logic.py](./app/domain_logic.py)\n"
    )


class DeliveryPipeline:
    """Autonomous multi-stage delivery loop: discover -> analyse -> plan -> implement -> examine -> gate -> commit -> deploy."""

    def __init__(
        self,
        config: HarnessConfig,
        store: StateStore,
        deployer: BlueGreenDeployer,
        llm: LLMClient,
        git_mgr: GitProductManager | None = None,
    ):
        self.config = config
        self.store = store
        self.deployer = deployer
        self.llm = llm
        self.git_mgr = git_mgr or GitProductManager(config)

    def _ledger_path(self, run_id: str) -> Path:
        safe = re.sub(r"[^a-zA-Z0-9_.-]+", "_", run_id or "run")
        return self.config.ledger_dir / f"{safe}.jsonl"

    async def run_order(
        self,
        *,
        order_id: str,
        run_id: str,
        kind: str,
        product_id: str,
        client_name: str,
        request_text: str,
        virtual_now: str,
        world: dict[str, Any],
        http_base_url: str = "",
    ) -> None:
        mcp_url = str(world.get("mcp_url") or "")
        factory_token = str(world.get("factory_token") or "")
        app_token = str(world.get("app_token") or "")
        ledger_file = self._ledger_path(run_id)

        mcp = AsyncMCPClient(
            mcp_url,
            factory_token,
            client_name=self.config.harness_name,
            client_version=self.config.harness_version,
            timeout_s=45.0,
            max_retries=4,
        )
        try:
            if kind == "change":
                await self._run_change_order(
                    mcp=mcp,
                    order_id=order_id,
                    run_id=run_id,
                    product_id=product_id,
                    client_name=client_name,
                    request_text=request_text,
                    world=world,
                    app_token=app_token,
                    ledger_file=ledger_file,
                    http_base_url=http_base_url,
                )
            else:
                await self._run_new_product(
                    mcp=mcp,
                    order_id=order_id,
                    run_id=run_id,
                    product_id=product_id,
                    client_name=client_name,
                    request_text=request_text,
                    virtual_now=virtual_now,
                    world=world,
                    app_token=app_token,
                    ledger_file=ledger_file,
                    http_base_url=http_base_url,
                )
        except Exception as e:
            logger.exception("Pipeline failed for order_id=%s kind=%s: %s", order_id, kind, e)
            self.store.update_order_status(
                order_id, state="failed", stage="error", note=f"Pipeline failed: {str(e)[:400]}"
            )
            self.store.record_stage(
                run_id=run_id,
                product_id=product_id,
                order_id=order_id,
                version="",
                stage="pipeline",
                harness="delivery-pipeline",
                model="none",
                outcome="failed",
                note=str(e)[:400],
                ledger_file=ledger_file,
            )
        finally:
            await mcp.close()

    async def _run_new_product(
        self,
        *,
        mcp: AsyncMCPClient,
        order_id: str,
        run_id: str,
        product_id: str,
        client_name: str,
        request_text: str,
        virtual_now: str,
        world: dict[str, Any],
        app_token: str,
        ledger_file: Path,
        http_base_url: str,
    ) -> None:
        version = "1.0.0"

        # Stage 1: Adaptive Discovery (reuse existing completed transcript on same run_id if resuming)
        t0 = time.perf_counter()
        self.store.update_order_status(
            order_id, state="discovering", stage="discover", note="Inspecting tools, policies, and interviewing client team"
        )
        safe_run = re.sub(r"[^a-zA-Z0-9_.-]+", "_", run_id or order_id or "run")
        existing_conv = self.config.conversations_dir / f"{safe_run}.json"
        if existing_conv.exists():
            from harness.discovery import DiscoveryResult
            cached_d = json.loads(existing_conv.read_text(encoding="utf-8"))
            if len(cached_d.get("qa_log") or []) >= 20:
                logger.info("Reusing %d recorded discovery Q&As for resumed run %s", len(cached_d["qa_log"]), run_id)
                disc = DiscoveryResult(
                    view_data=cached_d.get("view") or {},
                    tool_schemas=cached_d.get("tool_schemas") or {},
                    policy_pages=cached_d.get("policy_pages") or {},
                    reference_snapshots=cached_d.get("reference_snapshots") or {},
                    qa_log=cached_d.get("qa_log") or [],
                    conversation_path=str(existing_conv),
                )
            else:
                disc = await run_discovery(
                    config=self.config,
                    mcp=mcp,
                    llm=self.llm,
                    run_id=run_id,
                    order_id=order_id,
                    product_id=product_id,
                    request_text=request_text,
                )
        else:
            disc = await run_discovery(
                config=self.config,
                mcp=mcp,
                llm=self.llm,
                run_id=run_id,
                order_id=order_id,
                product_id=product_id,
                request_text=request_text,
            )
        if "ask_person" in disc.tool_schemas and not disc.qa_log:
            raise RuntimeError(
                "Discovery collected 0 Q&A answers despite ask_person being available (transient Sim Hours 502/503); aborting build so run stays in Phase 1"
            )
        self.store.record_stage(
            run_id=run_id,
            product_id=product_id,
            order_id=order_id,
            version=version,
            stage="discover",
            harness="autonomous-discovery",
            model=disc.model_used,
            prompt_tokens=disc.prompt_tokens,
            completion_tokens=disc.completion_tokens,
            cost_usd=disc.cost_usd,
            duration_s=time.perf_counter() - t0,
            outcome="ok",
            note=f"tools={len(disc.tool_schemas)}, policies={len(disc.policy_pages)}, qa={len(disc.qa_log)}",
            ledger_file=ledger_file,
        )

        # Optional legacy Halden fast-path (disabled by default; used only when explicitly opted in)
        if _is_halden_world(disc.tool_schemas, client_name):
            await self._run_halden_fastpath_new(
                mcp=mcp,
                order_id=order_id,
                run_id=run_id,
                product_id=product_id,
                client_name=client_name,
                world=world,
                app_token=app_token,
                disc=disc,
                ledger_file=ledger_file,
                http_base_url=http_base_url,
            )
            return

        # Provision per-product Git repository & tracked Issue #1 under bot identity
        repo = await self.git_mgr.ensure_product_repo(
            product_id=product_id, client_name=client_name, run_id=run_id
        )
        issue_num = await self.git_mgr.create_issue(
            repo,
            title=f"Initial product build: {client_name} v{version}",
            body=(
                f"Order `{order_id}` (run `{run_id}`).\n\n"
                f"**Client request:**\n> {request_text}\n\n"
                f"Discovery captured {len(disc.qa_log)} stakeholder Q&As and {len(disc.tool_schemas)} MCP tools."
            ),
            labels=["new-product", f"v{version}"],
        )

        # Stage 2: Analyse -> Compile Mold (mold.json + MOLD.md)
        t1 = time.perf_counter()
        self.store.update_order_status(
            order_id, state="building", stage="analyse", note="Compiling discovery answers into versioned Mold"
        )
        mold_path = repo.local_path / "mold.json"
        mold_md_path = repo.local_path / "MOLD.md"
        schemas_path = repo.local_path / "tool_schemas.json"
        if mold_path.exists() and mold_md_path.exists():
            mold = json.loads(mold_path.read_text(encoding="utf-8"))
            schemas_path.write_text(json.dumps(disc.tool_schemas, indent=2, ensure_ascii=False), encoding="utf-8")
            logger.info("Reusing existing compiled mold.json (%d rules) for %s", len(mold.get("rules") or []), product_id)
        else:
            mold_res = await compile_mold(
                llm=self.llm,
                run_id=run_id,
                order_id=order_id,
                product_id=product_id,
                client_name=client_name,
                request_text=request_text,
                virtual_now=virtual_now,
                discovery=disc,
                version=version,
            )
            mold = mold_res.mold
            mold_path.write_text(json.dumps(mold, indent=2, ensure_ascii=False), encoding="utf-8")
            mold_md_path.write_text(mold_res.markdown, encoding="utf-8")
            schemas_path.write_text(json.dumps(disc.tool_schemas, indent=2, ensure_ascii=False), encoding="utf-8")
            self.store.record_stage(
                run_id=run_id,
                product_id=product_id,
                order_id=order_id,
                version=version,
                stage="analyse",
                harness="staged-builder-analyse",
                model=mold_res.model_used,
                prompt_tokens=mold_res.prompt_tokens,
                completion_tokens=mold_res.completion_tokens,
                cost_usd=mold_res.cost_usd,
                duration_s=time.perf_counter() - t1,
                outcome="ok",
                note=f"rules={len(mold.get('rules') or [])}, defaults={len(mold.get('defaults') or [])}",
                ledger_file=ledger_file,
            )

        # Stage 3: Plan
        t2 = time.perf_counter()
        self.store.update_order_status(
            order_id, state="building", stage="plan", note="Planning deterministic domain logic and tool workflows"
        )
        plan_path = repo.local_path / "PLAN.md"
        if plan_path.exists() and plan_path.stat().st_size > 200:
            from harness.builder import PlanResult
            plan_res = PlanResult(plan_markdown=plan_path.read_text(encoding="utf-8"), model_used="cached")
            logger.info("Reusing existing PLAN.md for %s", product_id)
        else:
            plan_res = await generate_plan(
                llm=self.llm,
                run_id=run_id,
                mold=mold,
                tool_schemas=disc.tool_schemas,
            )
            plan_path.write_text(plan_res.plan_markdown, encoding="utf-8")
            self.store.record_stage(
                run_id=run_id,
                product_id=product_id,
                order_id=order_id,
                version=version,
                stage="plan",
                harness="staged-builder-plan",
                model=plan_res.model_used,
                prompt_tokens=plan_res.prompt_tokens,
                completion_tokens=plan_res.completion_tokens,
                cost_usd=plan_res.cost_usd,
                duration_s=time.perf_counter() - t2,
                outcome="ok",
                note="Wrote PLAN.md",
                ledger_file=ledger_file,
            )

        # Stage 4: Implement -> app/domain_logic.py
        t3 = time.perf_counter()
        self.store.update_order_status(
            order_id, state="building", stage="implement", note="Generating domain_logic.py from Mold and Plan"
        )
        build_res = await generate_domain_logic(
            llm=self.llm,
            run_id=run_id,
            mold=mold,
            plan_markdown=plan_res.plan_markdown,
            tool_schemas=disc.tool_schemas,
            reference_snapshots=disc.reference_snapshots,
        )
        logic_path = repo.local_path / "app" / "domain_logic.py"
        logic_path.write_text(build_res.code, encoding="utf-8")
        (repo.local_path / "README.md").write_text(
            _product_readme(product_id, client_name, version, run_id, mold), encoding="utf-8"
        )
        self.store.record_stage(
            run_id=run_id,
            product_id=product_id,
            order_id=order_id,
            version=version,
            stage="implement",
            harness="staged-builder-implement",
            model=build_res.model_used,
            prompt_tokens=build_res.prompt_tokens,
            completion_tokens=build_res.completion_tokens,
            cost_usd=build_res.cost_usd,
            duration_s=time.perf_counter() - t3,
            outcome="ok",
            note=f"Generated {len(build_res.code.splitlines())} lines of domain_logic.py",
            ledger_file=ledger_file,
        )

        # Stage 5: Independent Examiner -> Builder-Isolated Holdout Checks
        t4 = time.perf_counter()
        self.store.update_order_status(
            order_id, state="testing", stage="examine", note="Independent examiner generating isolated holdout suite"
        )
        ver_slug = version.replace(".", "_")
        existing_suite_path = self.config.holdouts_dir / product_id / f"holdout_suite_{ver_slug}.json"
        if existing_suite_path.exists():
            saved_suite = json.loads(existing_suite_path.read_text(encoding="utf-8"))
            from harness.examiner import HoldoutSuiteResult
            cov_path = self.config.holdouts_dir / product_id / f"rule_coverage_{ver_slug}.json"
            rule_cov = json.loads(cov_path.read_text(encoding="utf-8")) if cov_path.exists() else {}
            exam_res = HoldoutSuiteResult(
                suite_path=existing_suite_path,
                pytest_path=self.config.holdouts_dir / product_id / f"test_holdout_{ver_slug}.py",
                coverage_path=cov_path,
                suite=saved_suite,
                rule_coverage=rule_cov,
                model_used=str(saved_suite.get("examiner_model") or "gemini:gemini-3.1-flash-lite"),
            )
            logger.info("Reusing existing isolated holdout suite %s (%d cases)", existing_suite_path.name, len(saved_suite.get("cases") or []))
        else:
            exam_res = await generate_holdout_suite(
                config=self.config,
                llm=self.llm,
                run_id=run_id,
                product_id=product_id,
                version=version,
                mold=mold,
                tool_schemas=disc.tool_schemas,
            )
        self.store.record_stage(
            run_id=run_id,
            product_id=product_id,
            order_id=order_id,
            version=version,
            stage="examine",
            harness="isolated-holdout-examiner",
            model=exam_res.model_used,
            prompt_tokens=exam_res.prompt_tokens,
            completion_tokens=exam_res.completion_tokens,
            cost_usd=exam_res.cost_usd,
            duration_s=time.perf_counter() - t4,
            outcome="ok",
            note=f"cases={len(exam_res.suite['cases'])}, rule_coverage={exam_res.suite['rule_coverage_pct']}%",
            ledger_file=ledger_file,
        )

        # Stage 6: Verification Gate (pass^3 on money checks + Mutation Testing + Black-Box Repair Loop)
        t5 = time.perf_counter()
        self.store.update_order_status(
            order_id, state="testing", stage="gate", note="Running isolated holdout gate, pass^k trials, and mutation tests"
        )
        gate_rep = await run_verification_gate(
            config=self.config,
            product_id=product_id,
            version=version,
            run_id=run_id,
            mold=mold,
            tool_schemas=disc.tool_schemas,
            logic_path=logic_path,
            suite=exam_res.suite,
            run_mutations=True,
            llm=self.llm,
        )

        # Black-box repair loop (up to 2 repairs if gate fails, NEVER leaking holdout code!)
        repair_round = 0
        best_code = logic_path.read_text(encoding="utf-8")
        best_gate_rep = gate_rep
        while not gate_rep.passed and repair_round < 6:
            repair_round += 1
            logger.warning(
                "Gate failed for %s v%s (repair %d/6, best=%d/%d): %s",
                product_id,
                version,
                repair_round,
                best_gate_rep.passed_cases,
                best_gate_rep.total_cases,
                best_gate_rep.sanitized_failures[:5],
            )
            tr = time.perf_counter()
            try:
                rep_res = await repair_domain_logic(
                    llm=self.llm,
                    run_id=run_id,
                    mold=mold,
                    tool_schemas=disc.tool_schemas,
                    current_code=best_code,
                    blackbox_failures=best_gate_rep.sanitized_failures[:12],
                )
            except Exception as rep_err:
                logger.warning("Repair %d generation/validation failed (%s); keeping best candidate and retrying", repair_round, rep_err)
                continue
            logic_path.write_text(rep_res.code, encoding="utf-8")
            self.store.record_stage(
                run_id=run_id,
                product_id=product_id,
                order_id=order_id,
                version=version,
                stage=f"repair_{repair_round}",
                harness="staged-builder-implement",
                model=rep_res.model_used,
                prompt_tokens=rep_res.prompt_tokens,
                completion_tokens=rep_res.completion_tokens,
                cost_usd=rep_res.cost_usd,
                duration_s=time.perf_counter() - tr,
                outcome="ok",
                note=f"Patched {len(best_gate_rep.sanitized_failures)} black-box failures",
                ledger_file=ledger_file,
            )
            gate_rep = await run_verification_gate(
                config=self.config,
                product_id=product_id,
                version=version,
                run_id=run_id,
                mold=mold,
                tool_schemas=disc.tool_schemas,
                logic_path=logic_path,
                suite=exam_res.suite,
                run_mutations=True,
                llm=self.llm,
            )
            # Monotonic regression guard: never keep a repair that regresses passing cases
            if gate_rep.passed or (
                gate_rep.passed_cases > best_gate_rep.passed_cases
                or (
                    gate_rep.passed_cases == best_gate_rep.passed_cases
                    and len(gate_rep.sanitized_failures) <= len(best_gate_rep.sanitized_failures)
                )
            ):
                best_code = rep_res.code
                best_gate_rep = gate_rep
            else:
                logger.warning(
                    "Repair %d regressed (%d/%d < best %d/%d); rolling back to best candidate",
                    repair_round,
                    gate_rep.passed_cases,
                    gate_rep.total_cases,
                    best_gate_rep.passed_cases,
                    best_gate_rep.total_cases,
                )
                logic_path.write_text(best_code, encoding="utf-8")
                gate_rep = best_gate_rep

        if "practice_reset" in disc.tool_schemas:
            try:
                await mcp.call_tool("practice_reset", {})
            except Exception as e:
                logger.warning("practice_reset warning: %s", e)

        killed = sum(1 for m in gate_rep.mutation_results if m.get("killed"))
        total_mut = len(gate_rep.mutation_results)
        self.store.record_stage(
            run_id=run_id,
            product_id=product_id,
            order_id=order_id,
            version=version,
            stage="gate",
            harness="isolated-verification-gate",
            model="deterministic",
            duration_s=time.perf_counter() - t5,
            outcome="ok" if gate_rep.passed else "failed",
            note=(
                f"cases={gate_rep.passed_cases}/{gate_rep.total_cases}, "
                f"pass^k_money={gate_rep.pass_k_money_passed}/{gate_rep.pass_k_money_trials}, "
                f"mutants_killed={killed}/{total_mut}"
            ),
            ledger_file=ledger_file,
        )
        if not gate_rep.passed:
            raise RuntimeError(
                f"v{version} failed isolated verification gate after {repair_round} repairs: {gate_rep.sanitized_failures[:4]}"
            )

        # Stage 7: Commit & Push Product Repo under Harness Bot Identity
        commit_sha = self.git_mgr.commit_and_push(
            repo,
            version=version,
            issue_num=issue_num,
            run_id=run_id,
            summary=f"initial verified build for {client_name}",
        )
        await self.git_mgr.close_issue(
            repo,
            issue_num=issue_num,
            commit_sha=commit_sha,
            note=f"Verified by isolated gate ({gate_rep.passed_cases}/{gate_rep.total_cases} cases, mutants killed {killed}/{total_mut}).",
        )

        # Persist product metadata in SQLite (including repo path, commit, mold)
        self.store.upsert_product(
            product_id=product_id,
            run_id=run_id,
            client_name=client_name,
            world=world,
            tool_schemas=disc.tool_schemas,
            policy={
                "mode": "generated",
                "repo_path": str(repo.local_path),
                "repo_url": repo.public_repo_url,
                "commit_sha": commit_sha,
                "mold": mold,
            },
        )

        # Stage 8: Blue-Green Deploy v1.0.0
        t6 = time.perf_counter()
        self.store.update_order_status(
            order_id, state="deploying", stage="deploy", note=f"Starting v{version} and checking /health"
        )
        port = await self.deployer.deploy_generated_version(
            product_id=product_id,
            version=version,
            run_id=run_id,
            mold_path=mold_path,
            schemas_path=schemas_path,
            logic_path=logic_path,
            mcp_url=str(world.get("mcp_url") or ""),
            app_token=app_token,
        )
        self.store.record_stage(
            run_id=run_id,
            product_id=product_id,
            order_id=order_id,
            version=version,
            stage="deploy",
            harness="blue-green-deployer",
            model="none",
            duration_s=time.perf_counter() - t6,
            outcome="ok",
            commit_sha=commit_sha,
            note=f"Live on 127.0.0.1:{port} (issue #{issue_num})",
            ledger_file=ledger_file,
        )

        # Stage 9: mark_build_complete
        release_payload: dict[str, Any] = {
            "product_id": product_id,
            "version": version,
            "commit_sha": commit_sha,
            "notes": (
                f"Autonomous verified build v{version} (commit {commit_sha[:12]}, issue #{issue_num}); "
                f"{len(disc.qa_log)} discovery Q&As, {gate_rep.passed_cases}/{gate_rep.total_cases} holdouts, "
                f"{killed}/{total_mut} mutants killed."
            ),
        }
        if repo.public_repo_url and repo.public_repo_url.startswith("https://"):
            release_payload["repo_url"] = repo.public_repo_url
        if http_base_url:
            release_payload["webhook_url"] = f"{http_base_url}/webhooks/{product_id}"
            release_payload["endpoints"] = {"health": f"{http_base_url}/health"}

        mbc_res = await mcp.call_tool(
            "mark_build_complete",
            {"order_id": order_id, "release": release_payload},
        )
        logger.info("mark_build_complete(%s) -> %s", order_id, mbc_res)
        self.store.update_order_status(
            order_id,
            state="live",
            stage="live",
            note=f"Live on v{version} (port {port}, commit {commit_sha[:10]})",
            release_version=version,
        )

    async def _run_change_order(
        self,
        *,
        mcp: AsyncMCPClient,
        order_id: str,
        run_id: str,
        product_id: str,
        client_name: str,
        request_text: str,
        world: dict[str, Any],
        app_token: str,
        ledger_file: Path,
        http_base_url: str,
    ) -> None:
        prod = self.store.get_product(product_id) or self.store.get_product_by_run_id(run_id)
        if prod is None:
            raise RuntimeError(f"Cannot apply change order: product {product_id} not found")

        product_id = prod["product_id"]
        prod_meta = json.loads(prod["policy_json"] or "{}")
        tool_schemas = json.loads(prod["tool_schemas_json"] or "{}")
        new_version = _bump_minor_version(prod["active_version"] or "1.0.0")
        prod_world = json.loads(prod["world_json"] or "{}")
        effective_mcp_url = str(world.get("mcp_url") or prod_world.get("mcp_url") or "")
        effective_app_token = app_token or str(prod_world.get("app_token") or "")

        if prod_meta.get("mode") != "generated":
            await self._run_halden_fastpath_change(
                mcp=mcp,
                prod=prod,
                order_id=order_id,
                run_id=run_id,
                product_id=product_id,
                client_name=client_name,
                request_text=request_text,
                world=world,
                app_token=effective_app_token,
                ledger_file=ledger_file,
            )
            return

        repo = await self.git_mgr.ensure_product_repo(
            product_id=product_id,
            client_name=client_name or prod["client_name"],
            run_id=run_id,
        )
        mold_path = repo.local_path / "mold.json"
        mold_md_path = repo.local_path / "MOLD.md"
        schemas_path = repo.local_path / "tool_schemas.json"
        logic_path = repo.local_path / "app" / "domain_logic.py"

        current_mold = json.loads(mold_path.read_text(encoding="utf-8"))
        current_code = logic_path.read_text(encoding="utf-8")

        issue_num = await self.git_mgr.create_issue(
            repo,
            title=f"Change order {order_id}: v{new_version}",
            body=f"Live mid-shift change order `{order_id}` (run `{run_id}`).\n\n> {request_text}",
            labels=["change-order", f"v{new_version}"],
        )

        # Stage 1: Update Mold
        t0 = time.perf_counter()
        self.store.update_order_status(
            order_id, state="building", stage="change_analyse", note=f"Updating Mold for v{new_version}"
        )
        mold_res = await apply_change_to_mold(
            llm=self.llm,
            run_id=run_id,
            order_id=order_id,
            current_mold=current_mold,
            change_request_text=request_text,
            new_version=new_version,
        )
        updated_mold = mold_res.mold
        mold_path.write_text(json.dumps(updated_mold, indent=2, ensure_ascii=False), encoding="utf-8")
        mold_md_path.write_text(mold_res.markdown, encoding="utf-8")
        self.store.record_stage(
            run_id=run_id,
            product_id=product_id,
            order_id=order_id,
            version=new_version,
            stage="change_analyse",
            harness="staged-builder-analyse",
            model=mold_res.model_used,
            prompt_tokens=mold_res.prompt_tokens,
            completion_tokens=mold_res.completion_tokens,
            cost_usd=mold_res.cost_usd,
            duration_s=time.perf_counter() - t0,
            outcome="ok",
            note=f"Updated Mold to v{new_version}",
            ledger_file=ledger_file,
        )

        # Stage 2: Patch domain_logic.py cleanly while vPrev keeps serving!
        t1 = time.perf_counter()
        self.store.update_order_status(
            order_id, state="building", stage="change_implement", note=f"Patching domain_logic.py for v{new_version}"
        )
        patch_res = await patch_domain_logic_for_change(
            llm=self.llm,
            run_id=run_id,
            updated_mold=updated_mold,
            tool_schemas=tool_schemas,
            current_code=current_code,
            change_request_text=request_text,
            new_version=new_version,
        )
        # Write candidate version to versioned file so vPrev keeps running cleanly!
        safe_ver = new_version.replace(".", "_")
        cand_logic_path = repo.local_path / "app" / f"domain_logic_{safe_ver}.py"
        cand_mold_path = repo.local_path / f"mold_{safe_ver}.json"
        cand_logic_path.write_text(patch_res.code, encoding="utf-8")
        cand_mold_path.write_text(json.dumps(updated_mold, indent=2, ensure_ascii=False), encoding="utf-8")
        self.store.record_stage(
            run_id=run_id,
            product_id=product_id,
            order_id=order_id,
            version=new_version,
            stage="change_implement",
            harness="staged-builder-implement",
            model=patch_res.model_used,
            prompt_tokens=patch_res.prompt_tokens,
            completion_tokens=patch_res.completion_tokens,
            cost_usd=patch_res.cost_usd,
            duration_s=time.perf_counter() - t1,
            outcome="ok",
            note=f"Patched {len(patch_res.code.splitlines())} lines for v{new_version}",
            ledger_file=ledger_file,
        )

        # Stage 3: Independent Examiner + Verification Gate on vNext
        t2 = time.perf_counter()
        self.store.update_order_status(
            order_id, state="testing", stage="gate", note=f"Running isolated holdout gate on v{new_version}"
        )
        exam_res = await generate_holdout_suite(
            config=self.config,
            llm=self.llm,
            run_id=run_id,
            product_id=product_id,
            version=new_version,
            mold=updated_mold,
            tool_schemas=tool_schemas,
        )
        gate_rep = await run_verification_gate(
            config=self.config,
            product_id=product_id,
            version=new_version,
            run_id=run_id,
            mold=updated_mold,
            tool_schemas=tool_schemas,
            logic_path=cand_logic_path,
            suite=exam_res.suite,
            run_mutations=True,
            llm=self.llm,
        )
        change_repair = 0
        best_change_code = cand_logic_path.read_text(encoding="utf-8")
        best_change_rep = gate_rep
        while not gate_rep.passed and change_repair < 4:
            change_repair += 1
            logger.warning(
                "Change gate failed for %s v%s (repair %d/4, best=%d/%d): %s",
                product_id,
                new_version,
                change_repair,
                best_change_rep.passed_cases,
                best_change_rep.total_cases,
                best_change_rep.sanitized_failures[:5],
            )
            try:
                rep = await repair_domain_logic(
                    llm=self.llm,
                    run_id=run_id,
                    mold=updated_mold,
                    tool_schemas=tool_schemas,
                    current_code=best_change_code,
                    blackbox_failures=best_change_rep.sanitized_failures[:12],
                )
            except Exception as rep_err:
                logger.warning("Change repair %d failed (%s); keeping best candidate", change_repair, rep_err)
                continue
            cand_logic_path.write_text(rep.code, encoding="utf-8")
            gate_rep = await run_verification_gate(
                config=self.config,
                product_id=product_id,
                version=new_version,
                run_id=run_id,
                mold=updated_mold,
                tool_schemas=tool_schemas,
                logic_path=cand_logic_path,
                suite=exam_res.suite,
                run_mutations=True,
                llm=self.llm,
            )
            if gate_rep.passed or (
                gate_rep.passed_cases > best_change_rep.passed_cases
                or (
                    gate_rep.passed_cases == best_change_rep.passed_cases
                    and len(gate_rep.sanitized_failures) <= len(best_change_rep.sanitized_failures)
                )
            ):
                best_change_code = rep.code
                best_change_rep = gate_rep
            else:
                cand_logic_path.write_text(best_change_code, encoding="utf-8")
                gate_rep = best_change_rep

        killed = sum(1 for m in gate_rep.mutation_results if m.get("killed"))
        total_mut = len(gate_rep.mutation_results)
        self.store.record_stage(
            run_id=run_id,
            product_id=product_id,
            order_id=order_id,
            version=new_version,
            stage="gate",
            harness="isolated-verification-gate",
            model=exam_res.model_used,
            prompt_tokens=exam_res.prompt_tokens,
            completion_tokens=exam_res.completion_tokens,
            cost_usd=exam_res.cost_usd,
            duration_s=time.perf_counter() - t2,
            outcome="ok" if gate_rep.passed else "failed",
            note=f"cases={gate_rep.passed_cases}/{gate_rep.total_cases}, mutants={killed}/{total_mut}",
            ledger_file=ledger_file,
        )
        if not gate_rep.passed:
            raise RuntimeError(f"Change v{new_version} failed verification gate: {gate_rep.sanitized_failures[:4]}")

        # Promote verified candidate into main domain_logic.py, commit & push!
        logic_path.write_text(cand_logic_path.read_text(encoding="utf-8"), encoding="utf-8")
        commit_sha = self.git_mgr.commit_and_push(
            repo,
            version=new_version,
            issue_num=issue_num,
            run_id=run_id,
            summary=f"apply change order {order_id}",
        )
        await self.git_mgr.close_issue(
            repo,
            issue_num=issue_num,
            commit_sha=commit_sha,
            note=f"Change v{new_version} passed isolated gate ({gate_rep.passed_cases}/{gate_rep.total_cases}, mutants {killed}/{total_mut}).",
        )

        # Stage 4: Blue-Green Deploy vNext beside vPrev, health-check, atomic swap
        t3 = time.perf_counter()
        self.store.update_order_status(
            order_id, state="deploying", stage="blue_green_switch", note=f"Starting v{new_version} beside live version"
        )
        port = await self.deployer.deploy_generated_version(
            product_id=product_id,
            version=new_version,
            run_id=run_id,
            mold_path=cand_mold_path,
            schemas_path=schemas_path,
            logic_path=cand_logic_path,
            mcp_url=effective_mcp_url,
            app_token=effective_app_token,
        )
        self.store.upsert_product(
            product_id=product_id,
            run_id=run_id,
            client_name=client_name or prod["client_name"],
            world=world or prod_world,
            policy={
                "mode": "generated",
                "repo_path": str(repo.local_path),
                "repo_url": repo.public_repo_url,
                "commit_sha": commit_sha,
                "mold": updated_mold,
            },
        )
        self.store.record_stage(
            run_id=run_id,
            product_id=product_id,
            order_id=order_id,
            version=new_version,
            stage="deploy",
            harness="blue-green-deployer",
            model="none",
            duration_s=time.perf_counter() - t3,
            outcome="ok",
            commit_sha=commit_sha,
            note=f"Switched live traffic to v{new_version} on 127.0.0.1:{port} (issue #{issue_num})",
            ledger_file=ledger_file,
        )

        # Stage 5: report_change_live
        rcl_args: dict[str, Any] = {
            "order_id": order_id,
            "version": new_version,
            "commit_sha": commit_sha,
        }
        if http_base_url:
            rcl_args["endpoints"] = {"health": f"{http_base_url}/health"}
        rcl_res = await mcp.call_tool("report_change_live", rcl_args)
        logger.info("report_change_live(%s, %s) -> %s", order_id, new_version, rcl_res)
        self.store.update_order_status(
            order_id,
            state="live",
            stage="live",
            note=f"Change live on v{new_version} (port {port}, commit {commit_sha[:10]})",
            release_version=new_version,
        )

    # --- Optional Legacy Halden Fast-Path (kept for backward compatibility with Interim tests) ---

    async def _run_halden_fastpath_new(
        self,
        *,
        mcp: AsyncMCPClient,
        order_id: str,
        run_id: str,
        product_id: str,
        client_name: str,
        world: dict[str, Any],
        app_token: str,
        disc: Any,
        ledger_file: Path,
        http_base_url: str,
    ) -> None:
        version = "1.0.0"
        policy = PolicyConfig(version=version)
        self.store.upsert_product(
            product_id=product_id,
            run_id=run_id,
            client_name=client_name,
            world=world,
            tool_schemas=disc.tool_schemas,
            policy=policy.to_dict(),
        )
        ok, errs = run_policy_gate_checks(policy)
        if not ok:
            raise RuntimeError(f"v{version} verification gate failed: {errs}")
        if "practice_reset" in disc.tool_schemas:
            try:
                await mcp.call_tool("practice_reset", {})
            except Exception:
                pass
        port = await self.deployer.deploy_version(
            product_id=product_id,
            version=version,
            policy=policy,
            mcp_url=str(world.get("mcp_url") or ""),
            app_token=app_token,
            tool_schemas=disc.tool_schemas,
        )
        rel: dict[str, Any] = {"product_id": product_id, "version": version}
        if http_base_url:
            rel["webhook_url"] = f"{http_base_url}/webhooks/{product_id}"
        await mcp.call_tool("mark_build_complete", {"order_id": order_id, "release": rel})
        self.store.update_order_status(
            order_id, state="live", stage="live", note=f"Live on v{version} (port {port})", release_version=version
        )

    async def _run_halden_fastpath_change(
        self,
        *,
        mcp: AsyncMCPClient,
        prod: dict[str, Any],
        order_id: str,
        run_id: str,
        product_id: str,
        client_name: str,
        request_text: str,
        world: dict[str, Any],
        app_token: str,
        ledger_file: Path,
    ) -> None:
        old_policy = PolicyConfig.from_dict(json.loads(prod["policy_json"] or "{}"))
        tool_schemas = json.loads(prod["tool_schemas_json"] or "{}")
        new_version = _bump_minor_version(prod["active_version"] or old_policy.version)
        prod_world = json.loads(prod["world_json"] or "{}")
        new_policy = apply_change_order_to_policy(old_policy, request_text, new_version=new_version)
        ok, errs = run_policy_gate_checks(new_policy)
        if not ok:
            raise RuntimeError(f"Change v{new_version} failed verification gate: {errs}")
        port = await self.deployer.deploy_version(
            product_id=product_id,
            version=new_version,
            policy=new_policy,
            mcp_url=str(world.get("mcp_url") or prod_world.get("mcp_url") or ""),
            app_token=app_token,
            tool_schemas=tool_schemas,
        )
        await mcp.call_tool("report_change_live", {"order_id": order_id, "version": new_version})
        self.store.update_order_status(
            order_id, state="live", stage="live", note=f"Change live on v{new_version} (port {port})", release_version=new_version
        )
