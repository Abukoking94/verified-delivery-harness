from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger("harness.guardrails")

# Conservative per-1M token USD pricing table (used when gateway does not return exact cost)
MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    # (input_usd_per_1m, output_usd_per_1m)
    "gemini-3.5-flash-lite": (0.075, 0.30),
    "gemini-3.5-flash": (0.15, 0.60),
    "gemini-2.5-flash-lite": (0.075, 0.30),
    "gemini-2.5-flash": (0.15, 0.60),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1-nano": (0.10, 0.40),
    "gpt-4o": (2.50, 10.00),
    "claude-3-5-haiku": (0.80, 4.00),
    "claude-haiku-4-5": (0.80, 4.00),
    "claude-3-5-sonnet": (3.00, 15.00),
    "claude-sonnet-4": (3.00, 15.00),
    "claude-sonnet-4-5": (3.00, 15.00),
}


def estimate_cost_usd(model: str, prompt_tokens: int, completion_tokens: int, provider: str = "") -> float:
    """Estimate USD cost for a model call; free OpenRouter tiers cost $0."""
    m_low = (model or "").lower()
    if ":free" in m_low:
        return 0.0
    in_rate, out_rate = (0.20, 0.80)
    for key, rates in MODEL_PRICING_PER_1M.items():
        if key in m_low:
            in_rate, out_rate = rates
            break
    cost = (max(0, prompt_tokens) * in_rate + max(0, completion_tokens) * out_rate) / 1_000_000.0
    return round(cost, 6)


class BudgetExceededError(RuntimeError):
    """Raised when a run exceeds its configured USD budget."""


class KillSwitchEngagedError(RuntimeError):
    """Raised when the operator kill switch is triggered."""


@dataclass
class RunBudgetState:
    run_id: str
    budget_usd: float
    spent_usd: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    calls: int = 0


class GuardrailController:
    """Enforces per-run budgets, runtime kill switch, and test-mode safety invariants."""

    def __init__(self, *, default_budget_usd: float, kill_switch_path: Path):
        self.default_budget_usd = max(0.05, float(default_budget_usd))
        self.kill_switch_path = Path(kill_switch_path)
        self._lock = threading.RLock()
        self._runs: dict[str, RunBudgetState] = {}
        self._killed_runs: set[str] = set()

    def is_killed(self, run_id: str = "") -> bool:
        if os.environ.get("HARNESS_KILL_SWITCH") == "1":
            return True
        if self.kill_switch_path.exists():
            return True
        with self._lock:
            return bool(run_id and run_id in self._killed_runs)

    def trip_kill_switch(self, run_id: str = "") -> None:
        with self._lock:
            if run_id:
                self._killed_runs.add(run_id)
            else:
                self.kill_switch_path.parent.mkdir(parents=True, exist_ok=True)
                self.kill_switch_path.write_text("STOP\n", encoding="utf-8")

    def get_budget_state(self, run_id: str) -> RunBudgetState:
        key = run_id or "default"
        with self._lock:
            st = self._runs.get(key)
            if st is None:
                st = RunBudgetState(run_id=key, budget_usd=self.default_budget_usd)
                self._runs[key] = st
            return st

    def check_before_call(self, run_id: str, *, is_build_stage: bool = False) -> bool:
        """Raise if kill switch tripped or hard budget reached; return True if low-cost mode should activate."""
        if self.is_killed(run_id):
            raise KillSwitchEngagedError(f"Kill switch engaged for run {run_id}")
        st = self.get_budget_state(run_id)
        with self._lock:
            if st.spent_usd >= st.budget_usd:
                raise BudgetExceededError(
                    f"Run {st.run_id} exhausted budget (${st.spent_usd:.4f} / ${st.budget_usd:.2f})"
                )
            # Reserve 30% of budget for live shift deliveries so build never starves runtime
            if is_build_stage and st.spent_usd >= st.budget_usd * 0.70:
                logger.warning(
                    "Run %s reached 70%% of budget ($%.4f/$%.2f); switching build to economy tier",
                    st.run_id,
                    st.spent_usd,
                    st.budget_usd,
                )
                return True
            return st.spent_usd >= st.budget_usd * 0.85

    def record_usage(
        self,
        run_id: str,
        *,
        prompt_tokens: int,
        completion_tokens: int,
        cost_usd: float,
    ) -> RunBudgetState:
        st = self.get_budget_state(run_id)
        with self._lock:
            st.prompt_tokens += max(0, int(prompt_tokens))
            st.completion_tokens += max(0, int(completion_tokens))
            st.spent_usd = round(st.spent_usd + max(0.0, float(cost_usd)), 6)
            st.calls += 1
            return st
