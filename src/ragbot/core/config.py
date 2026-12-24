"""Central configuration. Fails fast with actionable messages when keys are missing."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[3]
CorpusName = Literal["unicom_5g", "cloud_pricing"]


@dataclass(frozen=True)
class LLMEndpoint:
    """单个 OpenAI 兼容 LLM 端点描述（用于 Gemini 主通道 + DeepSeek 兜底容灾）。"""

    provider: Literal["gemini", "deepseek"]
    api_key: str
    base_url: str
    model: str
    price_input_per_m: float
    price_output_per_m: float


@dataclass(frozen=True)
class CorpusPaths:
    """物理隔离的双语料路径配置，杜绝联通私有数据与 cloud_pricing 公开语料混用。"""

    corpus: CorpusName
    root_dir: Path
    derived_dir: Path
    chunks_path: Path
    index_path: Path
    eval_path: Path
    reports_dir: Path
    models_path: Path | None = None
    rules_path: Path | None = None


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(REPO_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Multi-Provider LLM orchestration (Gemini AI Studio primary + DeepSeek fallback)
    llm_provider: Literal["auto", "gemini", "deepseek"] = Field(
        default="auto",
        validation_alias=AliasChoices("LLM_PROVIDER", "RAGBOT_LLM_PROVIDER"),
    )
    gemini_api_key: str = Field(
        default="",
        validation_alias=AliasChoices("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    )
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    gemini_model: str = Field(
        default="gemini-2.5-flash",
        validation_alias=AliasChoices("GEMINI_MODEL", "LLM_MODEL"),
    )
    gemini_price_input_per_m: float = 1.0
    gemini_price_output_per_m: float = 4.0

    # DeepSeek (OpenAI-compatible fallback or primary when Gemini key is unset)
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-chat"

    # Embedding / rerank
    siliconflow_api_key: str = ""
    siliconflow_base_url: str = "https://api.siliconflow.cn/v1"
    embed_model: str = "BAAI/bge-m3"
    rerank_model: str = "BAAI/bge-reranker-v2-m3"

    # Judge
    judge_provider: str = "siliconflow"
    judge_model: str = ""

    # Optional Dify baseline
    dify_base_url: str = ""
    dify_api_key: str = ""

    # Active corpus mode: "unicom_5g" (private default) or "cloud_pricing" (public demo)
    corpus: CorpusName = Field(
        default="unicom_5g",
        validation_alias=AliasChoices("RAGBOT_CORPUS", "CORPUS"),
    )

    # Paths (Unicom 5G legacy defaults preserved for 100% backwards compatibility)
    data_dir: Path = REPO_ROOT / "data"
    raw_dir: Path = REPO_ROOT / "data" / "raw"
    corpus_dir: Path = REPO_ROOT / "data" / "corpus"
    eval_dir: Path = REPO_ROOT / "data" / "eval"
    derived_dir: Path = REPO_ROOT / "data" / "derived"
    index_dir: Path = REPO_ROOT / "data" / "index"
    public_cloud_pricing_dir: Path = REPO_ROOT / "data" / "public" / "cloud_pricing"

    def get_corpus_paths(self, corpus: CorpusName | None = None) -> CorpusPaths:
        """按语料名称返回物理隔离的数据、分块、索引与评测集路径。"""
        active: CorpusName = corpus or self.corpus
        if active == "cloud_pricing":
            root = self.public_cloud_pricing_dir
            return CorpusPaths(
                corpus="cloud_pricing",
                root_dir=root,
                derived_dir=root / "derived",
                chunks_path=root / "derived" / "chunks.json",
                index_path=root / "index" / "bm25.json",
                eval_path=root / "eval" / "golden_public.jsonl",
                reports_dir=root / "eval" / "reports",
                models_path=root / "models.json",
                rules_path=root / "pricing_rules.json",
            )
        if active == "unicom_5g":
            return CorpusPaths(
                corpus="unicom_5g",
                root_dir=self.data_dir,
                derived_dir=self.derived_dir,
                chunks_path=self.derived_dir / "chunks.json",
                index_path=self.index_dir / "bm25.json",
                eval_path=self.eval_dir / "golden_core.json",
                reports_dir=self.eval_dir / "reports",
            )
        raise ValueError(f"Unsupported corpus '{active}'. Expected 'unicom_5g' or 'cloud_pricing'.")

    # Retrieval defaults
    dense_top_k: int = 20
    bm25_top_k: int = 20
    rerank_top_k: int = 8
    max_context_chunks: int = 8

    # Runtime budgets
    llm_timeout_seconds: float = 60.0
    llm_max_retries: int = 2
    agent_max_steps: int = 6
    # 思考型模型（如 Gemini Thinking）会把内部推理 token 计入 max_tokens，1200 会导致正文被截断或为空；8192 兼容 Gemini 与 DeepSeek
    answer_max_tokens: int = 8192

    # Production guardrails & observability (Phase 5 — pricing.frontierbrief.app)
    trust_proxy: bool = Field(
        default=False,
        validation_alias=AliasChoices("TRUST_PROXY", "RAGBOT_TRUST_PROXY"),
    )
    turnstile_site_key: str = Field(
        default="",
        validation_alias=AliasChoices("CF_TURNSTILE_SITE_KEY", "TURNSTILE_SITE_KEY"),
    )
    turnstile_secret_key: str = Field(
        default="",
        validation_alias=AliasChoices("CF_TURNSTILE_SECRET_KEY", "TURNSTILE_SECRET_KEY"),
    )
    daily_budget_cny: float = Field(
        default=5.0,
        validation_alias=AliasChoices("DAILY_BUDGET_CNY", "RAGBOT_DAILY_BUDGET_CNY"),
    )
    trace_db_path: Path = Field(
        default=REPO_ROOT / "traces.db",
        validation_alias=AliasChoices("TRACE_DB_PATH", "RAGBOT_TRACE_DB_PATH"),
    )

    # Pricing (CNY per 1M tokens) — override when provider prices change
    price_input_per_m: float = 2.0
    price_output_per_m: float = 8.0

    def get_llm_endpoints(self) -> list[LLMEndpoint]:
        """按 llm_provider 返回有序的 LLM 端点列表（首位为主通道，次位为自动容灾兜底）。"""
        endpoints: list[LLMEndpoint] = []
        gemini = (
            LLMEndpoint(
                provider="gemini",
                api_key=self.gemini_api_key,
                base_url=self.gemini_base_url.rstrip("/"),
                model=self.gemini_model,
                price_input_per_m=self.gemini_price_input_per_m,
                price_output_per_m=self.gemini_price_output_per_m,
            )
            if self.gemini_api_key
            else None
        )
        deepseek = (
            LLMEndpoint(
                provider="deepseek",
                api_key=self.deepseek_api_key,
                base_url=self.deepseek_base_url.rstrip("/"),
                model=self.deepseek_model,
                price_input_per_m=self.price_input_per_m,
                price_output_per_m=self.price_output_per_m,
            )
            if self.deepseek_api_key
            else None
        )

        if self.llm_provider == "gemini":
            if gemini:
                endpoints.append(gemini)
            if deepseek:
                endpoints.append(deepseek)
        elif self.llm_provider == "deepseek":
            if deepseek:
                endpoints.append(deepseek)
            if gemini:
                endpoints.append(gemini)
        else:  # "auto": 有 Gemini Key 时优先走 AI Studio 额度，DeepSeek 自动兜底
            if gemini:
                endpoints.append(gemini)
            if deepseek:
                endpoints.append(deepseek)
        return endpoints

    def require_llm(self) -> None:
        if not self.get_llm_endpoints():
            raise RuntimeError(
                "No LLM API key configured. Set GEMINI_API_KEY (recommended) or DEEPSEEK_API_KEY in .env; "
                "offline evaluation on fixtures does not need it."
            )

    def require_embeddings(self) -> None:
        if not self.siliconflow_api_key:
            raise RuntimeError(
                "SILICONFLOW_API_KEY is missing (needed for bge-m3 embeddings/rerank). "
                "For offline tests use the hashing embedder (`--embedder hash`)."
            )


@lru_cache
def get_settings() -> Settings:
    return Settings()
