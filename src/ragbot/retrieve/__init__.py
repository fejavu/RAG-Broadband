"""Retriever protocol and the corpus router.

Corpus retrievers live with their pipelines:
- unicom_5g: ``ragbot.corpora.unicom_5g.retrieve``
- cloud_pricing: ``ragbot.corpora.cloud_pricing.retrieve``
"""

from ragbot.core.retrieve import Retriever, SearchHit
from ragbot.corpora.cloud_pricing.retrieve import CloudPricingRetriever
from ragbot.corpora.router import get_retriever

__all__ = ["CloudPricingRetriever", "Retriever", "SearchHit", "get_retriever"]
