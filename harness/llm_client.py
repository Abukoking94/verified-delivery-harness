from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any

import httpx

from harness.config import HarnessConfig
from harness.guardrails import GuardrailController, estimate_cost_usd
from harness.router import StageRouter

logger = logging.getLogger("harness.llm")


@dataclass
class LLMResult:
    data: dict[str, Any]
    model: str
    provider: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    latency_ms: int = 0
    raw_text: str = ""


def _extract_json_object(text: str) -> dict[str, Any]:
    s = (text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    try:
        obj = json.loads(s, strict=False)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    dec = json.JSONDecoder(strict=False)
    start = s.find("{")
    if start != -1:
        try:
            obj, _ = dec.raw_decode(s, start)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    match = re.search(r"\{[\s\S]*\}", s)
    if match:
        obj = json.loads(match.group(0), strict=False)
        if isinstance(obj, dict):
            return obj
    raise ValueError(f"Model did not return a valid JSON object: {s[:300]}")


def extract_code_block(text: str, lang: str = "python") -> str:
    """Extract fenced code block (handling both closed and unclosed fences cleanly)."""
    s = (text or "").strip()
    m = re.search(rf"```(?:{re.escape(lang)}|py)?\s*\n([\s\S]*?)```", s, flags=re.I)
    if m:
        return m.group(1).strip() + "\n"
    m2 = re.search(r"```\s*\n([\s\S]*?)```", s)
    if m2:
        return m2.group(1).strip() + "\n"
    # Handle truncated/unclosed opening fence
    m3 = re.match(rf"^```(?:{re.escape(lang)}|py)?\s*\n([\s\S]*)$", s, flags=re.I)
    if m3:
        return m3.group(1).strip() + "\n"
    return s + ("\n" if s and not s.endswith("\n") else "")


class LLMClient:
    """Multi-provider async LLM client with stage routing, Sandbox gateway auto-discovery, and budget guard."""

    def __init__(
        self,
        config: HarnessConfig,
        *,
        router: StageRouter | None = None,
        guardrails: GuardrailController | None = None,
    ):
        self.config = config
        self.router = router or StageRouter(config)
        self.guardrails = guardrails or GuardrailController(
            default_budget_usd=config.budget_usd,
            kill_switch_path=config.kill_switch_path,
        )
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(145.0, connect=20.0))
        self._gateway_probed = False
        self._exhausted_providers: dict[str, float] = {}

    async def close(self) -> None:
        await self._http.aclose()

    async def probe_gateway_models(self) -> None:
        """Discover models available on Sim Hours' OpenAI/Anthropic gateway endpoints."""
        if self._gateway_probed:
            return
        self._gateway_probed = True
        openai_models: list[str] = []
        anthropic_models: list[str] = []
        if self.config.openai_base_url and self.config.openai_api_key:
            try:
                url = f"{self.config.openai_base_url.rstrip('/')}/models"
                r = await self._http.get(
                    url,
                    headers={"Authorization": f"Bearer {self.config.openai_api_key}"},
                    timeout=10.0,
                )
                if r.status_code == 200:
                    body = r.json()
                    items = body.get("data") if isinstance(body, dict) else body
                    if isinstance(items, list):
                        for item in items:
                            mid = item.get("id") if isinstance(item, dict) else str(item)
                            if mid:
                                openai_models.append(str(mid))
                    logger.info("Discovered OpenAI gateway models: %s", openai_models[:10])
            except Exception as e:
                logger.warning("OpenAI gateway /models probe skipped: %s", e)

        if self.config.anthropic_base_url and self.config.anthropic_api_key:
            try:
                base = self.config.anthropic_base_url.rstrip("/")
                url = f"{base}/models" if base.endswith("/v1") else f"{base}/v1/models"
                r = await self._http.get(
                    url,
                    headers={
                        "x-api-key": self.config.anthropic_api_key,
                        "anthropic-version": "2023-06-01",
                    },
                    timeout=10.0,
                )
                if r.status_code == 200:
                    body = r.json()
                    items = body.get("data") if isinstance(body, dict) else body
                    if isinstance(items, list):
                        for item in items:
                            mid = item.get("id") if isinstance(item, dict) else str(item)
                            if mid:
                                anthropic_models.append(str(mid))
                    logger.info("Discovered Anthropic gateway models: %s", anthropic_models[:10])
            except Exception as e:
                logger.warning("Anthropic gateway /models probe skipped: %s", e)

        self.router.set_discovered_models(
            openai_models=openai_models,
            anthropic_models=anthropic_models,
        )

    def available_models(self) -> list[str]:
        models: list[str] = []
        for route in self.router.describe_routes():
            if route["provider"] and route["model"]:
                entry = f"{route['provider']}:{route['model']}"
                if entry not in models:
                    models.append(entry)
        return models or ["heuristic-fallback"]

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.0,
        stage: str = "runtime_extract",
        run_id: str = "",
        max_tokens: int = 4096,
    ) -> LLMResult:
        return await self._complete(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=temperature,
            stage=stage,
            run_id=run_id,
            expect_json=True,
            max_tokens=max_tokens,
        )

    async def complete_text(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.1,
        stage: str = "implement",
        run_id: str = "",
        max_tokens: int = 8192,
    ) -> LLMResult:
        return await self._complete(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=temperature,
            stage=stage,
            run_id=run_id,
            expect_json=False,
            max_tokens=max_tokens,
        )

    async def _complete(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        stage: str,
        run_id: str,
        expect_json: bool,
        max_tokens: int,
    ) -> LLMResult:
        await self.probe_gateway_models()
        is_build = stage not in {"runtime_extract"}
        economy_mode = self.guardrails.check_before_call(run_id, is_build_stage=is_build)
        route = self.router.route_for(stage, economy_mode=economy_mode)

        attempts: list[tuple[str, str]] = []
        if route.provider and route.model:
            attempts.append((route.provider, route.model))
        if route.fallback_provider and route.fallback_model:
            pair = (route.fallback_provider, route.fallback_model)
            if pair not in attempts:
                attempts.append(pair)

        # Additional safe fallbacks within allowed boundary
        if self.config.sandbox_mode:
            if self.config.openai_base_url and self.config.openai_api_key:
                for m in ("gpt-4o-mini", "gpt-4.1-mini"):
                    if ("openai-compat", m) not in attempts:
                        attempts.append(("openai-compat", m))
        else:
            if self.config.groq_api_key:
                for m in (self.config.builder_model, self.config.groq_fast_model):
                    if m and not m.startswith("@cf/") and ("groq", m) not in attempts:
                        attempts.append(("groq", m))
            if self.config.cloudflare_account_id and self.config.cloudflare_api_token:
                for m in (self.config.builder_model, self.config.analyst_model):
                    if m and m.startswith("@cf/") and ("cloudflare", m) not in attempts:
                        attempts.append(("cloudflare", m))
            if self.config.gemini_api_key:
                # Prefer fast, reliable Gemini models right after primary Gemini before slower fallbacks
                ordered_gemini = [self.config.extractor_model, "gemini-3.1-flash-lite", "gemini-3.1-flash-lite-preview"]
                insert_idx = 1 if (attempts and attempts[0][0] == "gemini") else len(attempts)
                for m in ordered_gemini:
                    if m and "/" not in m and ("gemini", m) not in attempts:
                        attempts.insert(insert_idx, ("gemini", m))
                        insert_idx += 1
            if self.config.openrouter_api_key:
                for m in (
                    self.config.fallback_openrouter_model,
                    "nvidia/nemotron-3.5-super-vl:free",
                ):
                    if m and ("openrouter", m) not in attempts:
                        attempts.append(("openrouter", m))

        # For build stages when Groq is primary, only fall back to Gemini after Groq finishes trying (so 120B writes the code!)
        if not self.config.sandbox_mode and stage in {"implement", "change_implement"} and self.config.groq_api_key:
            # Put a brief pause between consecutive Groq build calls if TPM was just used
            pass
        hard_timeout_s = 18.0 if stage == "runtime_extract" else (140.0 if stage == "implement" else 75.0)
        max_rounds = 1 if stage == "runtime_extract" else 4
        errors: list[str] = []
        for round_idx in range(max_rounds):
            round_errors: list[str] = []
            saw_transient = False
            for provider, model in attempts:
                if provider in self._exhausted_providers and time.monotonic() < self._exhausted_providers[provider]:
                    continue
                t0 = time.perf_counter()
                try:
                    if provider == "openai-compat":
                        coro = self._call_openai_compat(
                            base_url=self.config.openai_base_url,
                            api_key=self.config.openai_api_key,
                            model=model,
                            system_prompt=system_prompt,
                            user_prompt=user_prompt,
                            temperature=temperature,
                            provider="openai-compat",
                            expect_json=expect_json,
                            max_tokens=max_tokens,
                        )
                    elif provider == "anthropic-compat":
                        coro = self._call_anthropic_compat(
                            base_url=self.config.anthropic_base_url,
                            api_key=self.config.anthropic_api_key,
                            model=model,
                            system_prompt=system_prompt,
                            user_prompt=user_prompt,
                            temperature=temperature,
                            expect_json=expect_json,
                            max_tokens=max_tokens,
                        )
                    elif provider == "gemini":
                        coro = self._call_gemini(
                            model=model,
                            system_prompt=system_prompt,
                            user_prompt=user_prompt,
                            temperature=temperature,
                            expect_json=expect_json,
                            max_tokens=max_tokens,
                        )
                    elif provider == "groq":
                        # Keep prompt + max_tokens safely inside Groq's 8,000 TPM cap without starving code generation
                        est_in = int((len(system_prompt) + len(user_prompt)) / 3.2) + 150
                        groq_max = max(512, min(max_tokens, 7800 - est_in))
                        coro = self._call_openai_compat(
                            base_url="https://api.groq.com/openai/v1",
                            api_key=self.config.groq_api_key,
                            model=model,
                            system_prompt=system_prompt,
                            user_prompt=user_prompt,
                            temperature=temperature,
                            provider="groq",
                            expect_json=expect_json,
                            max_tokens=groq_max,
                        )
                    elif provider == "cloudflare":
                        coro = self._call_openai_compat(
                            base_url=f"https://api.cloudflare.com/client/v4/accounts/{self.config.cloudflare_account_id}/ai/v1",
                            api_key=self.config.cloudflare_api_token,
                            model=model,
                            system_prompt=system_prompt,
                            user_prompt=user_prompt,
                            temperature=temperature,
                            provider="cloudflare",
                            expect_json=expect_json,
                            max_tokens=min(max_tokens, 4096),
                        )
                    elif provider == "openrouter":
                        coro = self._call_openai_compat(
                            base_url="https://openrouter.ai/api/v1",
                            api_key=self.config.openrouter_api_key,
                            model=model,
                            system_prompt=system_prompt,
                            user_prompt=user_prompt,
                            temperature=temperature,
                            provider="openrouter",
                            expect_json=expect_json,
                            max_tokens=max_tokens,
                        )
                    else:
                        continue

                    res = await asyncio.wait_for(coro, timeout=hard_timeout_s)

                    res.latency_ms = int((time.perf_counter() - t0) * 1000)
                    if res.cost_usd <= 0.0:
                        res.cost_usd = estimate_cost_usd(
                            res.model, res.prompt_tokens, res.completion_tokens, provider=res.provider
                        )
                    self.guardrails.record_usage(
                        run_id,
                        prompt_tokens=res.prompt_tokens,
                        completion_tokens=res.completion_tokens,
                        cost_usd=res.cost_usd,
                    )
                    return res
                except Exception as e:
                    err_desc = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
                    resp_body = ""
                    if isinstance(e, httpx.HTTPStatusError) and e.response is not None:
                        try:
                            resp_body = e.response.text[:300]
                        except Exception:
                            resp_body = ""
                    round_errors.append(f"{provider}/{model}: {err_desc}")
                    logger.warning("LLM stage=%s %s/%s failed: %s %s", stage, provider, model, err_desc, resp_body[:120])
                    low_body = (err_desc + " " + resp_body).lower()
                    if "429" in err_desc and any(
                        k in low_body for k in ("per-day", "daily free", "10,000 neurons", "free-models-per-day", "perday")
                    ):
                        # Daily quota exhausted: skip this provider for 30 min instead of wasting latency on every call
                        self._exhausted_providers[provider] = time.monotonic() + 1800.0
                        logger.warning("Provider %s hit daily quota cap; bypassing for 30m", provider)
                    elif provider == "gemini" and "429" in err_desc and "exceeded your current quota" in low_body:
                        # Gemini free-tier RPM resets in ~15-30s; daily quota says PerDay/FreeTier
                        if any(k in low_body for k in ("perday", "free_tier_requests", "daily")):
                            self._exhausted_providers[provider] = time.monotonic() + 300.0
                            logger.warning("Provider gemini hit daily quota cap; bypassing for 5m")
                        else:
                            saw_transient = True
                            logger.info("Gemini RPM limit hit on %s; sleeping 15s", model)
                            await asyncio.sleep(15.0)
                    elif provider == "groq" and "429" in err_desc and stage not in {"runtime_extract", "discover"}:
                        # Groq per-minute TPM window resets quickly (~15-35s); wait once and retry the same 120B model!
                        saw_transient = True
                        wait_s = 22.0
                        m_sec = re.search(r"try again in\s+(\d+(?:\.\d+)?)s", resp_body, flags=re.I)
                        if m_sec:
                            wait_s = min(50.0, float(m_sec.group(1)) + 8.0)
                        logger.info("Groq TPM window hit on %s/%s; sleeping %.1fs before continuing", provider, model, wait_s)
                        await asyncio.sleep(wait_s)
                        est_in2 = int((len(system_prompt) + len(user_prompt)) / 3.2) + 150
                        groq_max2 = max(512, min(max_tokens, 7800 - est_in2))
                        try:
                            res2 = await asyncio.wait_for(
                                self._call_openai_compat(
                                    base_url="https://api.groq.com/openai/v1",
                                    api_key=self.config.groq_api_key,
                                    model=model,
                                    system_prompt=system_prompt,
                                    user_prompt=user_prompt,
                                    temperature=temperature,
                                    provider="groq",
                                    expect_json=expect_json,
                                    max_tokens=groq_max2,
                                ),
                                timeout=hard_timeout_s,
                            )
                            res2.latency_ms = int((time.perf_counter() - t0) * 1000)
                            if res2.cost_usd <= 0.0:
                                res2.cost_usd = estimate_cost_usd(
                                    res2.model, res2.prompt_tokens, res2.completion_tokens, provider=res2.provider
                                )
                            self.guardrails.record_usage(
                                run_id,
                                prompt_tokens=res2.prompt_tokens,
                                completion_tokens=res2.completion_tokens,
                                cost_usd=res2.cost_usd,
                            )
                            return res2
                        except Exception as e2:
                            logger.warning("Groq retry after TPM wait also failed: %s", e2)
                    elif isinstance(e, (httpx.HTTPError, asyncio.TimeoutError, TimeoutError, OSError)) or any(
                        tok in err_desc for tok in ("getaddrinfo", "Timeout", "ConnectError", "502", "503", "504", "429")
                    ):
                        saw_transient = True

            errors = round_errors
            if round_idx + 1 < max_rounds and saw_transient:
                backoff_s = min(30.0, 10.0 * (round_idx + 1))
                logger.warning(
                    "LLM stage=%s transient failure across all models (round %d/%d); retrying in %.0fs",
                    stage,
                    round_idx + 1,
                    max_rounds,
                    backoff_s,
                )
                await asyncio.sleep(backoff_s)
            else:
                break

        raise RuntimeError(f"All LLM attempts failed for stage={stage}: " + " | ".join(errors))

    async def _call_gemini(
        self,
        *,
        model: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        expect_json: bool,
        max_tokens: int,
    ) -> LLMResult:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            f"?key={self.config.gemini_api_key}"
        )
        gen_cfg: dict[str, Any] = {
            "temperature": temperature,
            "maxOutputTokens": max_tokens,
        }
        if expect_json:
            gen_cfg["responseMimeType"] = "application/json"
        if ("flash" in model.lower() or "pro" in model.lower()) and "lite" not in model.lower() and ("3" in model or "2.5" in model or "latest" in model.lower()):
            # Cap thinking tokens so thinking models never exhaust maxOutputTokens and truncate code/JSON
            gen_cfg["thinkingConfig"] = {"thinkingBudget": 1024}
        payload = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": gen_cfg,
        }
        resp = await self._http.post(url, json=payload)
        if resp.status_code == 429 and max_tokens > 2048:
            # Only sleep-retry 429 on heavy build stages; runtime_extract fails over immediately to next Gemini tier
            await asyncio.sleep(3.0)
            resp = await self._http.post(url, json=payload)
        if resp.status_code == 400 and "thinkingConfig" in resp.text:
            gen_cfg.pop("thinkingConfig", None)
            resp = await self._http.post(url, json=payload)
        resp.raise_for_status()
        body = resp.json()
        candidates = body.get("candidates", [])
        if not candidates:
            raise RuntimeError(f"No Gemini candidates: {body}")
        parts = candidates[0].get("content", {}).get("parts", [])
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought"))
        usage = body.get("usageMetadata", {})
        return LLMResult(
            data=_extract_json_object(text) if expect_json else {},
            model=model,
            provider="gemini",
            prompt_tokens=int(usage.get("promptTokenCount", 0)),
            completion_tokens=int(usage.get("candidatesTokenCount", 0)),
            raw_text=text,
        )

    async def _call_openai_compat(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        provider: str,
        expect_json: bool,
        max_tokens: int,
    ) -> LLMResult:
        url = f"{base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "model": model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if expect_json and provider not in {"openrouter", "cloudflare", "groq"}:
            payload["response_format"] = {"type": "json_object"}
        if provider == "openrouter":
            payload["reasoning"] = {"enabled": False}
        elif provider == "groq":
            if "gpt-oss" in model.lower():
                payload["reasoning_effort"] = "low"
            elif "qwen" in model.lower():
                payload["reasoning_effort"] = "none"
        resp = await self._http.post(url, headers=headers, json=payload)
        if resp.status_code == 400 and ("response_format" in resp.text or "reasoning" in resp.text):
            payload.pop("response_format", None)
            payload.pop("reasoning", None)
            payload.pop("reasoning_effort", None)
            resp = await self._http.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        body = resp.json()
        text = body["choices"][0]["message"]["content"] or ""
        usage = body.get("usage", {})
        cost = 0.0
        for hdr in ("x-simhours-cost-usd", "x-cost-usd"):
            if hdr in resp.headers:
                try:
                    cost = float(resp.headers[hdr])
                except ValueError:
                    pass
        return LLMResult(
            data=_extract_json_object(text) if expect_json else {},
            model=body.get("model") or model,
            provider=provider,
            prompt_tokens=int(usage.get("prompt_tokens", 0)),
            completion_tokens=int(usage.get("completion_tokens", 0)),
            cost_usd=cost,
            raw_text=text,
        )

    async def _call_anthropic_compat(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        expect_json: bool,
        max_tokens: int,
    ) -> LLMResult:
        base = base_url.rstrip("/")
        url = f"{base}/messages" if base.endswith("/v1") else f"{base}/v1/messages"
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
        }
        resp = await self._http.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        body = resp.json()
        blocks = body.get("content", [])
        text = "".join(
            b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"
        )
        usage = body.get("usage", {})
        return LLMResult(
            data=_extract_json_object(text) if expect_json else {},
            model=body.get("model") or model,
            provider="anthropic-compat",
            prompt_tokens=int(usage.get("input_tokens", 0)),
            completion_tokens=int(usage.get("output_tokens", 0)),
            raw_text=text,
        )
