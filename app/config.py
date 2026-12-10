"""Configuration for Vouch loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

_ENV_PATH = Path(__file__).resolve().parent.parent / ".env"

try:
    from dotenv import load_dotenv

    if _ENV_PATH.exists():
        load_dotenv(_ENV_PATH)
except ImportError:
    if _ENV_PATH.exists():
        for _line in _ENV_PATH.read_text(encoding="utf-8").splitlines():
            _line = _line.strip()
            if not _line or _line.startswith("#") or "=" not in _line:
                continue
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))


@dataclass(frozen=True)
class Settings:
    llm_api_key: str
    llm_model: str
    gemini_base_url: str
    gcp_project: str
    gcp_location: str
    shop_mcp_url: str
    shop_mcp_protocol_version: str
    mcp_call_timeout_s: float
    benchmarker_timeout_s: float
    benchmarker_max_steps: int
    mcp_cache_ttl_s: float
    guard_model: str
    guard_escalate_below: float
    web_fallback_timeout_s: float
    rate_limit_per_min: int
    web_risk_api_key: str
    investigator_max_tool_calls: int
    investigator_timeout_s: float
    search_exclude_domains: tuple
    young_domain_days: int
    established_domain_days: int
    vision_api_key: str
    vision_cache_dir: str


def get_settings() -> Settings:
    return Settings(
        llm_api_key=os.getenv("LLM_API_KEY") or os.getenv("GEMINI_API_KEY", ""),
        llm_model=os.getenv("LLM_MODEL", "gemini-4-neon"),
        gemini_base_url=os.getenv(
            "GEMINI_BASE_URL",
            "https://generativelanguage.googleapis.com/v1beta",
        ),
        # Without an API key, Gemini is called through Vertex AI with Google Application Default
        # Credentials (local: `gcloud auth application-default login`; Cloud Run: the service account).
        # The project defaults to the one those credentials belong to.
        gcp_project=os.getenv("GOOGLE_CLOUD_PROJECT", ""),
        gcp_location=os.getenv("GOOGLE_CLOUD_LOCATION", "global"),
        shop_mcp_url=os.getenv("SHOP_MCP_URL", "https://mcp.shop.com/"),
        shop_mcp_protocol_version=os.getenv("SHOP_MCP_PROTOCOL_VERSION", "2026-07-28"),
        mcp_call_timeout_s=float(os.getenv("MCP_CALL_TIMEOUT_S", "8.0")),
        benchmarker_timeout_s=float(os.getenv("BENCHMARKER_TIMEOUT_S", "20.0")),
        benchmarker_max_steps=int(os.getenv("BENCHMARKER_MAX_STEPS", "4")),
        mcp_cache_ttl_s=float(os.getenv("MCP_CACHE_TTL_S", "900.0")),
        # Small, fast model used for claim verification and chat parsing.
        guard_model=os.getenv("GUARD_MODEL", "gemini-4-hydrogen"),
        # Verifier answers below this confidence are re-checked with high thinking.
        guard_escalate_below=float(os.getenv("GUARD_ESCALATE_BELOW", "0.75")),
        web_fallback_timeout_s=float(os.getenv("WEB_FALLBACK_TIMEOUT_S", "25.0")),
        rate_limit_per_min=int(os.getenv("RATE_LIMIT_PER_MIN", "30")),
        web_risk_api_key=os.getenv("WEB_RISK_API_KEY", ""),
        investigator_max_tool_calls=int(os.getenv("INVESTIGATOR_MAX_TOOL_CALLS", "8")),
        investigator_timeout_s=float(os.getenv("INVESTIGATOR_TIMEOUT_S", "75")),
        # Eval switch: hide these sites from web_search (e.g. "bbb.org" for the strict run).
        search_exclude_domains=tuple(d for d in os.getenv("SEARCH_EXCLUDE_DOMAINS", "").split(",") if d.strip()),
        # Guardrail thresholds, fixed before the agent test set was run.
        young_domain_days=int(os.getenv("YOUNG_DOMAIN_DAYS", "365")),
        established_domain_days=int(os.getenv("ESTABLISHED_DOMAIN_DAYS", "1825")),
        # Reverse image search (Google Cloud Vision Web Detection). Results are cached per photo so
        # re-checks and eval reruns don't spend the quota again.
        vision_api_key=os.getenv("VISION_API_KEY", ""),
        vision_cache_dir=os.getenv("VISION_CACHE_DIR", str(_ENV_PATH.parent / ".cache" / "vision")),
    )
