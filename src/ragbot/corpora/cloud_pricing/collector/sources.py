"""定价采集源注册表加载模块（16 家全球原厂 + 4 家头部聚合平台）。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

DEFAULT_SOURCES_PATH = Path(__file__).resolve().parent / "sources.json"

ChannelType = Literal["first_party", "aggregator"]
RegionEdition = Literal["cn_mainland", "global_intl"]
FetchMode = Literal["html", "markdown", "json_api"]


class PricingSource(BaseModel):
    """单个官方定价采集源定义。"""

    source_id: str
    provider: str
    channel_type: ChannelType
    region: str
    region_edition: RegionEdition
    currency: Literal["USD", "CNY", "EUR"]
    china_filing_compliant: bool = False
    fetch_mode: FetchMode = "html"
    url: str
    keywords: list[str] = Field(default_factory=list)


def load_pricing_sources(
    path: Path | None = None,
    source_ids: list[str] | None = None,
    channel_type: ChannelType | None = None,
) -> list[PricingSource]:
    """加载并按可选条件过滤采集源列表。"""
    src_path = Path(path) if path else DEFAULT_SOURCES_PATH
    payload = json.loads(src_path.read_text(encoding="utf-8"))
    sources = [PricingSource.model_validate(item) for item in payload["sources"]]

    if channel_type is not None:
        sources = [s for s in sources if s.channel_type == channel_type]

    if source_ids:
        wanted = {sid.strip().lower() for sid in source_ids}
        sources = [s for s in sources if s.source_id.lower() in wanted]

    return sources
