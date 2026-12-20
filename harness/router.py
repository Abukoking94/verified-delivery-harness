from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from harness.config import HarnessConfig


@dataclass(frozen=True)
class StageRoute:
    stage: str
    harness_name: str
    provider: str  # openai-compat | anthropic-compat | gemini | openrouter
    model: str
    fallback_provider: str = ""
    fallback_model: str = ""
    reason: str = ""


class StageRouter:
    """Routes each delivery stage to an explicit (harness, provider, model) with builder/examiner separation."""

    def __init__(self, config: HarnessConfig):
        self.config = config
        self._discovered_openai_models: list[str] = []
        self._discovered_anthropic_models: list[str] = []

    def set_discovered_models(
        self,
        *,
        openai_models: list[str] | None = None,
        anthropic_models: list[str] | None = None,
    ) -> None:
        if openai_models:
            self._discovered_openai_models = [m for m in openai_models if m]
        if anthropic_models:
            self._discovered_anthropic_models = [m for m in anthropic_models if m]

    def _pick_gateway_model(self, kind: str) -> tuple[str, str]:
        """Choose (provider, model) from Sandbox gateway models.

        kind in {'fast', 'strong', 'examiner'}
        """
        oa = self._discovered_openai_models
        an = self._discovered_anthropic_models

        def _pick_from(cands: list[str], preferred_tokens: tuple[str, ...]) -> str:
            for tok in preferred_tokens:
                for m in cands:
                    if tok in m.lower():
                        return m
            return cands[0] if cands else ""

        if kind == "examiner":
            # Prefer a different model family (Anthropic) for examiner if available
            if self.config.anthropic_base_url and self.config.anthropic_api_key:
                m = _pick_from(an, ("sonnet", "haiku", "claude")) or "claude-3-5-haiku-latest"
                return ("anthropic-compat", m)
            if self.config.openai_base_url and self.config.openai_api_key:
                m = _pick_from(oa, ("claude", "gemini", "4.1-mini", "4o-mini", "mini")) or "gpt-4o-mini"
                return ("openai-compat", m)

        if kind == "strong":
            if self.config.openai_base_url and self.config.openai_api_key:
                m = _pick_from(oa, ("4.1-mini", "4o-mini", "flash", "sonnet", "4o", "gpt")) or "gpt-4o-mini"
                return ("openai-compat", m)
            if self.config.anthropic_base_url and self.config.anthropic_api_key:
                m = _pick_from(an, ("sonnet", "haiku", "claude")) or "claude-3-5-sonnet-latest"
                return ("anthropic-compat", m)

        # fast / runtime_extract
        if self.config.openai_base_url and self.config.openai_api_key:
            m = _pick_from(oa, ("nano", "flash-lite", "4o-mini", "mini", "haiku", "flash")) or "gpt-4o-mini"
            return ("openai-compat", m)
        if self.config.anthropic_base_url and self.config.anthropic_api_key:
            m = _pick_from(an, ("haiku", "claude")) or "claude-3-5-haiku-latest"
            return ("anthropic-compat", m)

        return ("", "")

    def route_for(self, stage: str, *, economy_mode: bool = False) -> StageRoute:
        st = (stage or "").lower()

        # 1. Sandbox / metered gateway routing (strictly uses Sim Hours gateway only)
        if self.config.sandbox_mode or (self.config.openai_base_url and self.config.openai_api_key):
            fast_p, fast_m = self._pick_gateway_model("fast")
            strong_p, strong_m = self._pick_gateway_model("strong")
            exam_p, exam_m = self._pick_gateway_model("examiner")
            if economy_mode:
                strong_p, strong_m = fast_p, fast_m
            if st in {"discover", "runtime_extract"}:
                return StageRoute(
                    stage=st,
                    harness_name="autonomous-discovery" if st == "discover" else "app-shell-extractor",
                    provider=fast_p,
                    model=fast_m,
                    fallback_provider=strong_p,
                    fallback_model=strong_m,
                    reason="Fast low-cost model for high-frequency Q&A planning and narrow extraction",
                )
            if st == "examine":
                return StageRoute(
                    stage=st,
                    harness_name="isolated-holdout-examiner",
                    provider=exam_p,
                    model=exam_m,
                    fallback_provider=fast_p,
                    fallback_model=fast_m,
                    reason="Separate model family from builder to prevent shared blind spots",
                )
            return StageRoute(
                stage=st,
                harness_name=f"staged-builder-{st}",
                provider=strong_p,
                model=strong_m,
                fallback_provider=fast_p,
                fallback_model=fast_m,
                reason="Stronger reasoning/coding model for mold compilation, planning, and implementation",
            )

        # 2. Local non-sandbox routing (Cross-family: Groq Llama 3.3 70B Builder + Google Gemini Examiner/Extractor)
        has_groq = bool(self.config.groq_api_key)
        has_cf = bool(self.config.cloudflare_account_id and self.config.cloudflare_api_token)
        if st in {"discover", "runtime_extract"}:
            prov = "gemini" if self.config.gemini_api_key else ("groq" if has_groq else ("cloudflare" if has_cf else ("openrouter" if self.config.openrouter_api_key else "")))
            mod = (
                self.config.extractor_model if prov == "gemini"
                else (self.config.groq_fast_model if prov == "groq" else (self.config.analyst_model if prov == "cloudflare" else (self.config.fallback_openrouter_model if prov == "openrouter" else "")))
            )
            fb_p = "groq" if (prov == "gemini" and has_groq) else ("cloudflare" if (prov == "gemini" and has_cf) else ("openrouter" if (prov == "gemini" and self.config.openrouter_api_key) else ""))
            fb_m = self.config.groq_fast_model if fb_p == "groq" else (self.config.analyst_model if fb_p == "cloudflare" else (self.config.fallback_openrouter_model if fb_p == "openrouter" else ""))
            return StageRoute(
                stage=st,
                harness_name="autonomous-discovery" if st == "discover" else "app-shell-extractor",
                provider=prov,
                model=mod,
                fallback_provider=fb_p,
                fallback_model=fb_m,
                reason="Low-latency flash-lite model keeps per-delivery cost near zero with instant Groq Llama failover",
            )

        builder_uses_groq = has_groq and (
            self.config.builder_model.startswith("openai/")
            or self.config.builder_model.startswith("qwen/")
            or self.config.builder_model.startswith("llama-")
        )
        builder_uses_cf = (not builder_uses_groq) and has_cf and self.config.builder_model.startswith("@cf/")
        builder_uses_openrouter = (not builder_uses_groq) and (not builder_uses_cf) and ("/" in self.config.builder_model) and bool(self.config.openrouter_api_key)

        if st == "examine":
            # Strictly enforce opposite model family & provider from Builder
            if (builder_uses_groq or builder_uses_cf or builder_uses_openrouter) and self.config.gemini_api_key:
                ex_mod = self.config.examiner_model if "/" not in self.config.examiner_model else self.config.extractor_model
                return StageRoute(
                    stage=st,
                    harness_name="isolated-holdout-examiner",
                    provider="gemini",
                    model=ex_mod,
                    fallback_provider="groq" if has_groq else ("cloudflare" if has_cf else "gemini"),
                    fallback_model=self.config.builder_model if has_groq else (self.config.analyst_model if has_cf else "gemini-3.1-flash-lite"),
                    reason="Cross-family examiner (Google Gemini) strictly separated from Groq Llama 3.3 70B builder",
                )
            if has_groq:
                ex_mod = self.config.examiner_model if (self.config.examiner_model.startswith("openai/") or self.config.examiner_model.startswith("qwen/")) else "openai/gpt-oss-120b"
                return StageRoute(
                    stage=st,
                    harness_name="isolated-holdout-examiner",
                    provider="groq",
                    model=ex_mod,
                    fallback_provider="groq",
                    fallback_model=self.config.groq_fast_model,
                    reason="Cross-family examiner (Groq GPT-OSS-120B) strictly separated from Google Gemini builder",
                )
            if has_cf:
                return StageRoute(
                    stage=st,
                    harness_name="isolated-holdout-examiner",
                    provider="cloudflare",
                    model=self.config.analyst_model,
                    fallback_provider="gemini" if self.config.gemini_api_key else "cloudflare",
                    fallback_model=self.config.extractor_model if self.config.gemini_api_key else self.config.builder_model,
                    reason="Cross-family examiner (Meta Llama 3.3 70B on Cloudflare) independent from builder",
                )
            if self.config.openrouter_api_key:
                ex_mod = self.config.examiner_model if "/" in self.config.examiner_model else self.config.fallback_openrouter_model
                return StageRoute(
                    stage=st,
                    harness_name="isolated-holdout-examiner",
                    provider="openrouter",
                    model=ex_mod,
                    fallback_provider="gemini" if self.config.gemini_api_key else "openrouter",
                    fallback_model=self.config.extractor_model if self.config.gemini_api_key else self.config.fallback_openrouter_model,
                    reason="Cross-family examiner (OpenRouter) independent from Gemini builder",
                )
            return StageRoute(
                stage=st,
                harness_name="isolated-holdout-examiner",
                provider="gemini",
                model=self.config.extractor_model,
                reason="Fallback to separate Gemini tier when no second provider is configured",
            )

        # analyse, plan, implement, change_build
        if builder_uses_groq:
            if st in {"analyse", "plan"} or economy_mode:
                return StageRoute(
                    stage=st,
                    harness_name=f"staged-builder-{st}",
                    provider="groq",
                    model=self.config.groq_fast_model,
                    fallback_provider="groq",
                    fallback_model=self.config.builder_model,
                    reason="Fast Groq GPT-OSS-20B for Mold compilation and planning so GPT-OSS-120B keeps a fresh TPM bucket for coding",
                )
            return StageRoute(
                stage=st,
                harness_name=f"staged-builder-{st}",
                provider="groq",
                model=self.config.builder_model,
                fallback_provider="groq",
                fallback_model=self.config.groq_fast_model,
                reason="Frontier Groq GPT-OSS-120B for complete, bug-free Python domain implementation and repairs",
            )

        if builder_uses_cf:
            if st in {"analyse", "plan"} or economy_mode:
                return StageRoute(
                    stage=st,
                    harness_name=f"staged-builder-{st}",
                    provider="cloudflare",
                    model=self.config.analyst_model,
                    fallback_provider="cloudflare",
                    fallback_model=self.config.builder_model,
                    reason="Meta Llama 3.3 70B on Cloudflare Workers AI for exhaustive Mold compilation and architecture planning",
                )
            return StageRoute(
                stage=st,
                harness_name=f"staged-builder-{st}",
                provider="cloudflare",
                model=self.config.builder_model,
                fallback_provider="cloudflare",
                fallback_model=self.config.analyst_model,
                reason="Qwen 2.5 Coder 32B Instruct on Cloudflare Workers AI for complete, bug-free Python domain implementation",
            )

        if builder_uses_openrouter:
            mod = self.config.fallback_openrouter_model if economy_mode else self.config.builder_model
            return StageRoute(
                stage=st,
                harness_name=f"staged-builder-{st}",
                provider="openrouter",
                model=mod,
                fallback_provider="openrouter",
                fallback_model=self.config.fallback_openrouter_model,
                reason="Frontier OpenRouter model for accurate spec compilation and domain code generation",
            )

        primary_model = self.config.extractor_model if economy_mode else self.config.builder_model
        return StageRoute(
            stage=st,
            harness_name=f"staged-builder-{st}",
            provider="gemini" if self.config.gemini_api_key else ("groq" if has_groq else "openrouter"),
            model=primary_model if self.config.gemini_api_key else (self.config.groq_fast_model if has_groq else self.config.fallback_openrouter_model),
            fallback_provider="groq" if has_groq else ("openrouter" if self.config.openrouter_api_key else ""),
            fallback_model="openai/gpt-oss-120b" if has_groq else self.config.fallback_openrouter_model,
            reason="Google Gemini 3 Flash Preview (1M context, high TPM) for complete spec compilation, planning, and Python implementation",
        )

    def describe_routes(self) -> list[dict[str, Any]]:
        stages = ["discover", "analyse", "plan", "implement", "examine", "runtime_extract"]
        return [
            {
                "stage": r.stage,
                "harness": r.harness_name,
                "provider": r.provider,
                "model": r.model,
                "fallback": f"{r.fallback_provider}:{r.fallback_model}" if r.fallback_model else "",
                "reason": r.reason,
            }
            for r in (self.route_for(s) for s in stages)
        ]
