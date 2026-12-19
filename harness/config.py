from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
ROOT_ENV = BASE_DIR.parent / ".env"
WEEK1_ENV = BASE_DIR.parent / "week1-router" / ".env"


def load_environment() -> None:
    """Load week2-harness/.env first, then optionally inherit LLM keys from workspace/.env or week1-router/.env."""
    local_env = BASE_DIR / ".env"
    if local_env.exists():
        load_dotenv(local_env, override=False)
    for extra_env in (ROOT_ENV, WEEK1_ENV):
        if extra_env.exists():
            for raw_line in extra_env.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                if key in {"GEMINI_API_KEY", "OPENROUTER_API_KEY", "OPENAI_API_KEY", "CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_TOKEN", "GROQ_API_KEY"} and val:
                    if not os.environ.get(key):
                        os.environ[key] = val


@dataclass(frozen=True)
class HarnessConfig:
    simhours_host: str
    relay_key: str
    signing_secret: str
    port: int
    harness_name: str
    harness_version: str
    repo_url: str
    workdir: Path
    gemini_api_key: str
    openrouter_api_key: str
    openai_api_key: str
    openai_base_url: str
    extractor_model: str
    fallback_openrouter_model: str
    holdouts_dir: Path = BASE_DIR.parent / "week2-holdouts"
    anthropic_base_url: str = ""
    anthropic_api_key: str = ""
    cloudflare_account_id: str = ""
    cloudflare_api_token: str = ""
    groq_api_key: str = ""
    sandbox_mode: bool = False
    budget_usd: float = 5.0
    builder_model: str = "openai/gpt-oss-120b"
    analyst_model: str = "openai/gpt-oss-120b"
    groq_fast_model: str = "openai/gpt-oss-20b"
    examiner_model: str = "gemini-3.1-flash-lite"
    git_remote: str = ""
    git_author_name: str = "verified-delivery-harness[bot]"
    git_author_email: str = "verified-delivery-harness[bot]@users.noreply.github.com"
    github_owner: str = ""
    github_token: str = ""
    public_base_url: str = ""

    @property
    def relay_url(self) -> str:
        return f"{self.simhours_host.rstrip('/')}/api/mcp/relay"

    @property
    def db_path(self) -> Path:
        return self.workdir / "harness_state.db"

    @property
    def products_dir(self) -> Path:
        return self.workdir / "products"

    @property
    def conversations_dir(self) -> Path:
        if self.sandbox_mode:
            return self.workdir / "conversations"
        return BASE_DIR / "conversations"

    @property
    def deliveries_dir(self) -> Path:
        if self.sandbox_mode:
            return self.workdir / "deliveries"
        return BASE_DIR / "deliveries"

    @property
    def ledger_dir(self) -> Path:
        if self.sandbox_mode:
            return self.workdir / "ledger"
        return BASE_DIR / "ledger"

    @property
    def kill_switch_path(self) -> Path:
        return self.workdir / "KILL_SWITCH"


def get_config() -> HarnessConfig:
    load_environment()
    workdir = Path(os.environ.get("SIMHOURS_WORKDIR") or (BASE_DIR / "runtime_data"))
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / "products").mkdir(parents=True, exist_ok=True)

    openai_base = (
        os.environ.get("SIMHOURS_MODEL_OPENAI_BASE_URL")
        or os.environ.get("OPENAI_BASE_URL")
        or ""
    ).strip()
    anthropic_base = (
        os.environ.get("SIMHOURS_MODEL_ANTHROPIC_BASE_URL")
        or os.environ.get("ANTHROPIC_BASE_URL")
        or ""
    ).strip()
    gateway_key = os.environ.get("SIMHOURS_MODEL_API_KEY", "").strip()
    openai_key = (gateway_key or os.environ.get("OPENAI_API_KEY") or "").strip()
    anthropic_key = (gateway_key or os.environ.get("ANTHROPIC_API_KEY") or "").strip()
    git_remote = os.environ.get("SIMHOURS_GIT_REMOTE", "").strip()

    sandbox_mode = bool(
        os.environ.get("HARNESS_SANDBOX_MODE") == "1"
        or os.environ.get("SIMHOURS_MODEL_OPENAI_BASE_URL")
        or os.environ.get("SIMHOURS_MODEL_ANTHROPIC_BASE_URL")
        or git_remote
    )

    # Keep holdouts strictly OUTSIDE the products/ workspace tree
    default_holdouts = (
        (workdir / "isolated_holdouts")
        if sandbox_mode
        else (BASE_DIR.parent / "week2-holdouts")
    )
    holdouts_dir = Path(os.environ.get("HARNESS_HOLDOUT_DIR") or default_holdouts)
    holdouts_dir.mkdir(parents=True, exist_ok=True)

    for d in (
        (workdir / "conversations") if sandbox_mode else (BASE_DIR / "conversations"),
        (workdir / "deliveries") if sandbox_mode else (BASE_DIR / "deliveries"),
        (workdir / "ledger") if sandbox_mode else (BASE_DIR / "ledger"),
    ):
        d.mkdir(parents=True, exist_ok=True)

    try:
        budget_usd = float(os.environ.get("SIMHOURS_BUDGET_USD") or os.environ.get("HARNESS_BUDGET_USD") or "5.0")
    except ValueError:
        budget_usd = 5.0

    return HarnessConfig(
        simhours_host=os.environ.get("SIMHOURS_HOST", "https://simhours.10academy.org").strip(),
        relay_key=os.environ.get("SIMHOURS_RELAY_KEY", "").strip(),
        signing_secret=os.environ.get("SIMHOURS_SIGNING_SECRET", "").strip(),
        port=int(os.environ.get("PORT", "8787")),
        harness_name=os.environ.get("HARNESS_NAME", "verified-delivery-harness").strip(),
        harness_version=os.environ.get("HARNESS_VERSION", "1.0.0").strip(),
        repo_url=os.environ.get("HARNESS_REPO_URL", "").strip(),
        workdir=workdir,
        holdouts_dir=holdouts_dir,
        gemini_api_key="" if sandbox_mode else os.environ.get("GEMINI_API_KEY", "").strip(),
        openrouter_api_key="" if sandbox_mode else os.environ.get("OPENROUTER_API_KEY", "").strip(),
        cloudflare_account_id="" if sandbox_mode else os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip(),
        cloudflare_api_token="" if sandbox_mode else os.environ.get("CLOUDFLARE_API_TOKEN", "").strip(),
        groq_api_key="" if sandbox_mode else os.environ.get("GROQ_API_KEY", "").strip(),
        openai_api_key=openai_key,
        openai_base_url=openai_base,
        anthropic_base_url=anthropic_base,
        anthropic_api_key=anthropic_key,
        sandbox_mode=sandbox_mode,
        budget_usd=budget_usd,
        extractor_model=os.environ.get("EXTRACTOR_MODEL", "gemini-3.1-flash-lite").strip(),
        builder_model=os.environ.get("BUILDER_MODEL", "openai/gpt-oss-120b").strip(),
        analyst_model=os.environ.get("ANALYST_MODEL", "openai/gpt-oss-120b").strip(),
        groq_fast_model=os.environ.get("GROQ_FAST_MODEL", "openai/gpt-oss-20b").strip(),
        examiner_model=os.environ.get(
            "EXAMINER_MODEL", "gemini-3.1-flash-lite"
        ).strip(),
        fallback_openrouter_model=os.environ.get(
            "FALLBACK_OPENROUTER_MODEL", "nvidia/nemotron-3.5-super-vl:free"
        ).strip(),
        git_remote=git_remote,
        git_author_name=os.environ.get("HARNESS_GIT_NAME", "verified-delivery-harness[bot]").strip(),
        git_author_email=os.environ.get(
            "HARNESS_GIT_EMAIL", "verified-delivery-harness[bot]@users.noreply.github.com"
        ).strip(),
        github_owner=os.environ.get("HARNESS_GITHUB_OWNER", "").strip(),
        github_token=os.environ.get("HARNESS_GITHUB_TOKEN", "").strip(),
        public_base_url=os.environ.get("HARNESS_PUBLIC_BASE_URL", "").strip(),
    )
