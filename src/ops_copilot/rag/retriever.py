import json
from collections import Counter
from collections.abc import Sequence
from math import fsum, hypot, isfinite, log1p
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal

from pydantic import BaseModel, PositiveInt

from ops_copilot.rag.embeddings import EmbeddingProvider, tokenize_mixed
from ops_copilot.rag.models import DocumentChunk, RetrievedChunk

_BM25_K1 = 1.5
_BM25_B = 0.75
_RRF_K = 60
# Generic request wording is weak evidence even when it is rare in the corpus.
_QUERY_STOPWORDS = frozenset({"需要", "多少", "哪些", "什么", "是否", "可以", "能否"})


class _StoredIndex(BaseModel):
    version: Literal[1] = 1
    chunks: list[DocumentChunk]
    vectors: list[list[float]]
    term_counts: list[dict[str, PositiveInt]]


def _normalize(vector: Sequence[float]) -> list[float]:
    if not vector or not all(isfinite(value) for value in vector):
        raise ValueError("索引和查询向量必须非空且只包含有限数值")
    norm = hypot(*vector)
    return [value / norm for value in vector] if norm else list(vector)


class HybridRetriever:
    def __init__(
        self, chunks: Sequence[DocumentChunk], embedding_provider: EmbeddingProvider
    ) -> None:
        texts = [f"{chunk.heading_path}\n{chunk.text}" for chunk in chunks]
        index = _StoredIndex(
            chunks=list(chunks),
            vectors=embedding_provider.embed(texts) if texts else [],
            term_counts=[dict(Counter(tokenize_mixed(text))) for text in texts],
        )
        self._set_index(index, embedding_provider)

    @property
    def chunk_count(self) -> int:
        return len(self._index.chunks)

    def _set_index(
        self, index: _StoredIndex, embedding_provider: EmbeddingProvider
    ) -> None:
        count = len(index.chunks)
        if len(index.vectors) != count or len(index.term_counts) != count:
            raise ValueError("索引中的切块、向量和词频数量不一致")
        if len({len(vector) for vector in index.vectors}) > 1:
            raise ValueError("索引向量维度不一致")
        self._index = index
        self._embedding_provider = embedding_provider
        self._unit_vectors = [_normalize(vector) for vector in index.vectors]
        self._document_lengths = [sum(terms.values()) for terms in index.term_counts]
        self._average_length = (
            sum(self._document_lengths) / count if count else 0
        ) or 1
        frequencies = Counter(term for terms in index.term_counts for term in terms)
        self._idf = {
            term: log1p((count - frequency + 0.5) / (frequency + 0.5))
            for term, frequency in frequencies.items()
        }

    def _bm25_scores(self, query: str) -> list[float]:
        tokens = set(tokenize_mixed(query)) - _QUERY_STOPWORDS
        # For multi-character queries, Han bigrams avoid matches on isolated common characters.
        terms = sorted(
            {term for term in tokens if term.isascii() or len(term) > 1} or tokens
        )
        scores = []
        for counts, length in zip(self._index.term_counts, self._document_lengths):
            scale = _BM25_K1 * (1 - _BM25_B + _BM25_B * length / self._average_length)
            score = sum(
                self._idf[term] * counts[term] * (_BM25_K1 + 1) / (counts[term] + scale)
                for term in terms
                if term in counts
            )
            scores.append(float(score))
        return scores

    def retrieve(self, query: str, top_k: int = 4) -> list[RetrievedChunk]:
        if top_k <= 0:
            raise ValueError("top_k 必须大于 0")
        if not self._index.chunks or not query.strip():
            return []
        query_vectors = self._embedding_provider.embed([query])
        if len(query_vectors) != 1 or len(query_vectors[0]) != len(
            self._unit_vectors[0]
        ):
            raise ValueError(
                "查询向量与索引维度不一致，请使用当前 Embedding 配置重建索引"
            )
        query_vector = _normalize(query_vectors[0])
        vector_scores = [
            max(-1.0, min(1.0, fsum(a * b for a, b in zip(query_vector, vector))))
            for vector in self._unit_vectors
        ]
        bm25_scores = self._bm25_scores(query)
        fused: dict[int, float] = {}
        chunks = self._index.chunks
        for scores in (bm25_scores, vector_scores):
            ranked = sorted(
                (i for i, score in enumerate(scores) if score > 0),
                key=lambda i: (-scores[i], chunks[i].chunk_id),
            )
            for rank, i in enumerate(ranked, start=1):
                fused[i] = fused.get(i, 0.0) + 1 / (_RRF_K + rank)
        best = sorted(
            fused,
            key=lambda i: (
                -fused[i],
                -bm25_scores[i],
                -vector_scores[i],
                chunks[i].chunk_id,
            ),
        )[:top_k]
        return [
            RetrievedChunk(
                chunk=chunks[i],
                bm25_score=bm25_scores[i],
                vector_score=vector_scores[i],
                rrf_score=fused[i],
                rank=rank,
            )
            for rank, i in enumerate(best, start=1)
        ]

    def save(self, path: str | Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary: Path | None = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", suffix=".tmp", dir=path.parent, delete=False
            ) as output:
                temporary = Path(output.name)
                json.dump(
                    self._index.model_dump(),
                    output,
                    ensure_ascii=False,
                    allow_nan=False,
                )
            temporary.replace(path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    @classmethod
    def load(
        cls, path: str | Path, embedding_provider: EmbeddingProvider
    ) -> "HybridRetriever":
        index = _StoredIndex.model_validate_json(Path(path).read_text(encoding="utf-8"))
        retriever = cls.__new__(cls)
        retriever._set_index(index, embedding_provider)
        return retriever
