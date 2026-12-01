from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
data = json.loads((ROOT / "data" / "derived" / "html_structure.json").read_text(encoding="utf-8"))
print("type", type(data).__name__, "n", len(data))
for i in (20, 21, 22):
    table = data[i]
    print("===", i, table["heading"], "rows", len(table.get("sample_rows", [])))
    print("HEADER", table["header"])
    for row in table.get("sample_rows", []):
        print("ROW", row)
