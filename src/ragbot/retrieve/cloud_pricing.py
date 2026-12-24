"""Compatibility shim. Retriever: ragbot.corpora.cloud_pricing.retrieve. Router: ragbot.corpora.router."""

from __future__ import annotations

import importlib as _importlib

_impl = _importlib.import_module("ragbot.corpora.cloud_pricing.retrieve")
_router = _importlib.import_module("ragbot.corpora.router")
globals().update({name: value for name, value in vars(_impl).items() if not name.startswith("_")})
get_retriever = _router.get_retriever


def __getattr__(name: str) -> object:
    if name == "get_retriever":
        return get_retriever
    return getattr(_impl, name)
