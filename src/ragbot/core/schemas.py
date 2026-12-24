"""Retrieval records shared by every corpus.

Domain models (products, promotions, pricing tools) stay inside their corpus
package. ``Chunk.kind`` is a plain string so each corpus can name its own
chunk types without growing a shared enum.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class SourceRef(BaseModel):
    document: str
    table_index: int | None = None
    row_index: int | None = None
    section: str | None = None


class Chunk(BaseModel):
    """One retrievable passage.

    ``kind`` is unconstrained here. ``unicom_5g`` uses product, product_summary,
    promotion, rule, and doc. ``cloud_pricing`` uses model_pricing and pricing_rule.
    """

    chunk_id: str
    kind: str
    text: str
    product_ids: list[str] = Field(default_factory=list)
    section: str | None = None
    source: SourceRef
    metadata: dict[str, Any] = Field(default_factory=dict)
