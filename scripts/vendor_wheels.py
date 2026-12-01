"""Vendor a few pure-Python wheels into ``.pylibs`` without pip.

Why this exists: in the Windows sandbox used for development, ``pip install``
fails because pip creates its build-tracker file with ``O_EXCL`` and the
sandbox rejects that flag. Ordinary file writes work, so this helper downloads
wheels straight from PyPI with ``urllib`` and unzips them next to the source
tree. On a normal machine use ``pip install -e ".[dev]"`` instead.

Usage:
    python scripts/vendor_wheels.py                 # default set
    python scripts/vendor_wheels.py rank-bm25 ...   # explicit packages
"""

from __future__ import annotations

import json
import pathlib
import sys
import urllib.request
import zipfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
TARGET = ROOT / ".pylibs"
DEFAULT_PACKAGES = ["pydantic-settings", "rank-bm25", "pytest-httpx"]


def _pick_wheel(urls: list[dict]) -> dict | None:
    wheels = [u for u in urls if u["packagetype"] == "bdist_wheel"]
    for suffix in ("py3-none-any.whl", "cp313-none-win_amd64.whl", "cp313-cp313-win_amd64.whl"):
        matches = [u for u in wheels if u["filename"].endswith(suffix)]
        if matches:
            return matches[0]
    return None


def install(package: str) -> None:
    meta = json.load(urllib.request.urlopen(f"https://pypi.org/pypi/{package}/json", timeout=60))
    picked = _pick_wheel(meta["urls"])
    if picked is None:
        raise SystemExit(f"no compatible wheel found for {package}: {[u['filename'] for u in meta['urls']]}")
    payload = urllib.request.urlopen(picked["url"], timeout=120).read()
    TARGET.mkdir(parents=True, exist_ok=True)
    wheel_path = TARGET / picked["filename"]
    wheel_path.write_bytes(payload)
    with zipfile.ZipFile(wheel_path) as zf:
        zf.extractall(TARGET)
    print(f"vendored {picked['filename']} -> {TARGET}")


def main(argv: list[str]) -> int:
    packages = argv or DEFAULT_PACKAGES
    for package in packages:
        install(package)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
