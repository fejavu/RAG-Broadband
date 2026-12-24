"""按语料把查询交给对应子项目的检索器。BM25 引擎共用，扩展词和加权各管各的。"""

from __future__ import annotations

from ragbot.core.bm25 import BM25Index
from ragbot.core.config import CorpusName, Settings, get_settings
from ragbot.core.retrieve import Retriever
from ragbot.corpora.cloud_pricing.retrieve import CloudPricingRetriever


def get_retriever(corpus: CorpusName | None = None, settings: Settings | None = None) -> Retriever:
    """双语料物理隔离检索路由：按 corpus 加载互不交叉的 BM25 索引与专属检索器。"""
    cfg = settings or get_settings()
    active: CorpusName = corpus or cfg.corpus
    paths = cfg.get_corpus_paths(active)

    if not paths.index_path.exists():
        raise FileNotFoundError(
            f"BM25 index for corpus='{active}' not found at {paths.index_path}. "
            + (
                "Run `python -m ragbot.ingest.cloud_pricing` first."
                if active == "cloud_pricing"
                else "Run `python -m ragbot.index.bm25` first."
            )
        )

    index = BM25Index.load(paths.index_path)
    if active == "cloud_pricing":
        return CloudPricingRetriever(index)
    # 延迟导入联通 5G 私有检索器，确保纯公开版镜像/导出仓在不含 unicom_5g 目录时也能正常运行
    from ragbot.corpora.unicom_5g.retrieve import BoostedRetriever

    return BoostedRetriever(index)
