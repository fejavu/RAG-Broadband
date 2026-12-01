"""Retriever interfaces and implementations."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from ragbot.schemas import Chunk


@dataclass(frozen=True)
class SearchHit:
    chunk: Chunk
    score: float
    rank: int


class Retriever(Protocol):
    def search(self, query: str, top_k: int = 10, kinds: set[str] | None = None) -> list[tuple[Chunk, float]]: ...
