"""Chinese-aware BM25 index over structured chunks."""

from __future__ import annotations

import json
import re
from pathlib import Path

import jieba
from rank_bm25 import BM25Okapi

from ragbot.core.schemas import Chunk

_WORD_RE = re.compile(r"[0-9a-zA-Z\u4e00-\u9fff]")


def tokenize(text: str) -> list[str]:
    lowered = text.lower()
    tokens = [token.strip() for token in jieba.cut_for_search(lowered)]
    return [token for token in tokens if token and _WORD_RE.search(token)]


class BM25Index:
    def __init__(self, chunks: list[Chunk], k1: float = 1.5, b: float = 0.75) -> None:
        self.chunks = chunks
        self.k1 = k1
        self.b = b
        self.tokens = [tokenize(chunk.text) for chunk in chunks]
        self._bm25 = BM25Okapi(self.tokens, k1=k1, b=b)

    def search(self, query: str, top_k: int = 10, kinds: set[str] | None = None) -> list[tuple[Chunk, float]]:
        query_tokens = tokenize(query)
        if not query_tokens:
            return []
        scores = self._bm25.get_scores(query_tokens)
        ranked = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)
        results: list[tuple[Chunk, float]] = []
        for index in ranked:
            if scores[index] <= 0:
                break
            chunk = self.chunks[index]
            if kinds is not None and chunk.kind not in kinds:
                continue
            results.append((chunk, float(scores[index])))
            if len(results) >= top_k:
                break
        return results

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "k1": self.k1,
            "b": self.b,
            "entries": [{"chunk": chunk.model_dump(), "tokens": tokens} for chunk, tokens in zip(self.chunks, self.tokens)],
        }
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "BM25Index":
        payload = json.loads(path.read_text(encoding="utf-8"))
        chunks = [Chunk.model_validate(entry["chunk"]) for entry in payload["entries"]]
        index = cls.__new__(cls)
        index.chunks = chunks
        index.k1 = payload["k1"]
        index.b = payload["b"]
        index.tokens = [entry["tokens"] for entry in payload["entries"]]
        index._bm25 = BM25Okapi(index.tokens, k1=index.k1, b=index.b)
        return index


def build_index(chunks_path: Path, out_path: Path) -> BM25Index:
    payload = json.loads(chunks_path.read_text(encoding="utf-8"))
    chunks = [Chunk.model_validate(item) for item in payload]
    index = BM25Index(chunks)
    index.save(out_path)
    return index


def main(argv: list[str] | None = None) -> int:
    import argparse

    from ragbot.core.config import get_settings

    settings = get_settings()
    parser = argparse.ArgumentParser(description="Build the BM25 index from chunks.json")
    parser.add_argument("--chunks", type=Path, default=settings.derived_dir / "chunks.json")
    parser.add_argument("--out", type=Path, default=settings.index_dir / "bm25.json")
    args = parser.parse_args(argv)
    index = build_index(args.chunks, args.out)
    print(f"BM25 index built: {len(index.chunks)} chunks -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
