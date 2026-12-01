from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
for extra in (REPO / "src", REPO / ".pylibs"):
    if extra.exists():
        sys.path.insert(0, str(extra))
