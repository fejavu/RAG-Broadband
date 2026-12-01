"""Central configuration. Fails fast with actionable messages when keys are missing."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(REPO_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # LLM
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

    # Paths
    data_dir: Path = REPO_ROOT / "data"
    raw_dir: Path = REPO_ROOT / "data" / "raw"
    corpus_dir: Path = REPO_ROOT / "data" / "corpus"
    eval_dir: Path = REPO_ROOT / "data" / "eval"
    derived_dir: Path = REPO_ROOT / "data" / "derived"
    index_dir: Path = REPO_ROOT / "data" / "index"

    # Retrieval defaults
    dense_top_k: int = 20
    bm25_top_k: int = 20
    rerank_top_k: int = 8
    max_context_chunks: int = 8

    # Runtime budgets
    llm_timeout_seconds: float = 60.0
    llm_max_retries: int = 2
    agent_max_steps: int = 6
    answer_max_tokens: int = 1200

    # Pricing (CNY per 1M tokens) — override when provider prices change
    price_input_per_m: float = 2.0
    price_output_per_m: float = 8.0

    def require_llm(self) -> None:
        if not self.deepseek_api_key:
            raise RuntimeError(
                "DEEPSEEK_API_KEY is missing. Copy .env.example to .env and fill it in; "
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
