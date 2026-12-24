"""Compatibility shim. Implementation: ragbot.corpora.cloud_pricing.eval.public_ablation."""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _extra in (_REPO_ROOT / "src", _REPO_ROOT / ".pylibs"):
    if _extra.exists() and str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

import importlib as _importlib  # noqa: E402

_impl = _importlib.import_module("ragbot.corpora.cloud_pricing.eval.public_ablation")
_public = {name: value for name, value in vars(_impl).items() if not name.startswith("_")}
globals().update(_public)


def __getattr__(name: str) -> object:
    return getattr(_impl, name)


if __name__ == "__main__":
    raise SystemExit(_impl.main())
