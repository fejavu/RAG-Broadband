"""Typed records shared by ingestion, retrieval, evaluation and serving."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class SourceRef(BaseModel):
    document: str
    table_index: int | None = None
    row_index: int | None = None
    section: str | None = None


class Product(BaseModel):
    product_id: str
    name: str
    series: str
    series_label: str
    tier: str | None = None
    monthly_fee_yuan: int | None = None
    voice_minutes: int | None = None
    data_gb: int | None = None
    broadband_mbps: int | None = None
    sub_broadband_mbps: int | None = None
    install_fee_yuan: int | None = None
    attributes: dict[str, str] = Field(default_factory=dict)
    effective_from: str | None = None
    effective_to: str | None = None
    source: SourceRef

    def card_text(self) -> str:
        lines = [
            f"产品卡片｜{self.series_label}",
            f"产品名称：{self.name}",
            f"产品ID：{self.product_id}",
        ]
        if self.monthly_fee_yuan is not None:
            lines.append(f"档位：{self.monthly_fee_yuan}元/月")
        if self.voice_minutes is not None:
            lines.append(f"移网语音：{self.voice_minutes}分钟/月")
        if self.data_gb is not None:
            lines.append(f"移网流量：{self.data_gb}GB/月")
        if self.broadband_mbps is not None:
            lines.append(f"宽带：{self.broadband_mbps}M")
        if self.sub_broadband_mbps is not None:
            lines.append(f"副宽：{self.sub_broadband_mbps}M")
        if self.install_fee_yuan is not None:
            fee = f"{self.install_fee_yuan}元"
            raw = self.attributes.get("安装调测费") or self.attributes.get("调测费（不含副宽）") or ""
            note = raw.replace(str(self.install_fee_yuan), "", 1).strip()
            lines.append(f"安装调测费：{fee}" + (f"（{note}）" if note and len(note) <= 80 else ""))
        if self.effective_from:
            lines.append(f"业务上线时间：{self.effective_from}")
        if self.effective_to:
            lines.append(f"业务下线时间：{self.effective_to}")
        for key, value in self.attributes.items():
            if not value or len(value) > 220:
                continue
            if self._is_duplicated_attribute(key):
                continue
            lines.append(f"{key}：{value}")
        return "\n".join(lines)

    @staticmethod
    def _is_duplicated_attribute(key: str) -> bool:
        return any(marker in key for marker in ("产品ID", "产品名称", "档位", "语音", "流量", "宽带（M）", "调测费", "上线时间", "下线时间"))


class Promotion(BaseModel):
    promotion_id: str
    name: str
    content: str
    valid_period: str | None = None
    requirements: str | None = None
    liability: str | None = None
    effective_from: str | None = None
    effective_to: str | None = None
    source: SourceRef

    def card_text(self) -> str:
        lines = [f"促销活动｜{self.name}", f"活动ID：{self.promotion_id}", f"活动内容：{self.content}"]
        if self.valid_period:
            lines.append(f"有效期限：{self.valid_period}")
        if self.requirements and self.requirements not in {"无", "-"}:
            lines.append(f"在网要求：{self.requirements}")
        if self.liability and self.liability not in {"无", "-"}:
            lines.append(f"违约责任：{self.liability}")
        return "\n".join(lines)


class Rule(BaseModel):
    rule_id: str
    topic: str
    text: str
    quote: str
    section: str
    applies_to: list[str] = Field(default_factory=list)
    effective_from: str | None = None
    effective_to: str | None = None
    tags: list[str] = Field(default_factory=list)

    def card_text(self) -> str:
        return f"业务规则｜{self.topic}\n{self.text}"


class Chunk(BaseModel):
    chunk_id: str
    kind: Literal["product", "product_summary", "promotion", "rule", "doc"]
    text: str
    product_ids: list[str] = Field(default_factory=list)
    section: str | None = None
    source: SourceRef
    metadata: dict[str, Any] = Field(default_factory=dict)
