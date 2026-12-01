"""Golden evaluation cases."""

from __future__ import annotations

from pathlib import Path

import json
from pydantic import BaseModel, Field

from ragbot.config import get_settings


class GoldenCase(BaseModel):
    id: str
    category: str
    difficulty: str = ""
    points: int = 1
    refusal: bool = False
    question: str
    expect: list[str] = Field(default_factory=list)
    must_contain: list[str] = Field(default_factory=list)
    targets: list[str] = Field(default_factory=list)
    product_ids: list[str] = Field(default_factory=list)
    rule_ids: list[str] = Field(default_factory=list)


def load_cases(path: Path | None = None) -> list[GoldenCase]:
    settings = get_settings()
    source = path or settings.eval_dir / "golden_core.json"
    payload = json.loads(source.read_text(encoding="utf-8"))
    return [GoldenCase.model_validate(item) for item in payload["cases"]]


def match_target(chunk, target: str) -> bool:  # noqa: ANN001 - duck-typed Chunk
    prefix, _, value = target.partition(":")
    if prefix == "id":
        return value in chunk.product_ids or value in chunk.chunk_id
    if prefix == "rule":
        return chunk.metadata.get("rule_id") == value
    if prefix == "kw":
        return value in chunk.text
    raise ValueError(f"unknown target prefix: {target}")
