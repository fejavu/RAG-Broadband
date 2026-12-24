"""Compatibility shim. Implementation: ragbot.core.config."""

from __future__ import annotations

import importlib as _importlib

_impl = _importlib.import_module("ragbot.core.config")
_public = {name: value for name, value in vars(_impl).items() if not name.startswith("_")}
globals().update(_public)


def __getattr__(name: str) -> object:
    return getattr(_impl, name)
