"""A small, dependency-free retrieval layer.

This is lexical RAG, not neural RAG: chunks are scored with BM25, which is a
strong baseline for code, notes, and technical prose. The important part is
the contract — every returned chunk keeps its source and offsets so the model
can cite what it used.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")

_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "has",
    "have", "he", "her", "his", "i", "in", "is", "it", "its", "of", "on",
    "or", "that", "the", "their", "them", "they", "this", "to", "was",
    "were", "will", "with", "you", "your",
}


@dataclass(frozen=True)
class Chunk:
    text: str
    source: str
    start: int
    end: int
    chunk_id: str


@dataclass(frozen=True)
class RetrievedChunk:
    chunk: Chunk
    score: float


def tokenize(text: str) -> list[str]:
    return [
        token.lower()
        for token in _TOKEN_RE.findall(text or "")
        if len(token) >= 2 and token.lower() not in _STOPWORDS
    ]


def chunk_text(
    text: str,
    source: str = "document",
    chunk_size: int = 1000,
    overlap: int = 150,
) -> list[Chunk]:
    """Split text into overlapping chunks while preserving offsets."""
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    overlap = max(0, min(overlap, chunk_size - 1))
    if not text:
        return []

    chunks: list[Chunk] = []
    start = 0
    index = 0
    while start < len(text):
        end = min(start + chunk_size, len(text))
        segment = text[start:end]
        chunks.append(
            Chunk(
                text=segment,
                source=source,
                start=start,
                end=end,
                chunk_id=f"{source}#{index}",
            )
        )
        if end >= len(text):
            break
        start = end - overlap
        index += 1
    return chunks


def _bm25(
    query_terms: list[str],
    chunks: list[Chunk],
    k1: float = 1.5,
    b: float = 0.75,
) -> list[RetrievedChunk]:
    if not query_terms or not chunks:
        return []

    doc_terms = [tokenize(chunk.text) for chunk in chunks]
    doc_lengths = [len(terms) for terms in doc_terms]
    average_length = (sum(doc_lengths) / len(doc_lengths)) or 1.0

    document_frequency: Counter[str] = Counter()
    for terms in doc_terms:
        document_frequency.update(set(terms))

    results: list[RetrievedChunk] = []
    total_docs = len(chunks)
    for chunk, terms, length in zip(chunks, doc_terms, doc_lengths):
        term_frequency = Counter(terms)
        score = 0.0
        for query_term in query_terms:
            frequency = term_frequency.get(query_term, 0)
            if frequency == 0:
                continue
            df = document_frequency[query_term]
            idf = math.log(1.0 + (total_docs - df + 0.5) / (df + 0.5))
            denominator = frequency + k1 * (1.0 - b + b * length / average_length)
            score += idf * (frequency * (k1 + 1.0)) / denominator
        if score > 0:
            results.append(RetrievedChunk(chunk=chunk, score=score))

    results.sort(key=lambda item: item.score, reverse=True)
    return results


def retrieve(
    text: str,
    query: str,
    *,
    source: str = "document",
    top_k: int = 5,
    chunk_size: int = 1000,
    overlap: int = 150,
) -> list[RetrievedChunk]:
    """Return the best-matching chunks for a query."""
    chunks = chunk_text(text, source=source, chunk_size=chunk_size, overlap=overlap)
    return _bm25(tokenize(query), chunks)[: max(1, top_k)]


def format_context(results: list[RetrievedChunk], max_chars: int = 6000) -> str:
    """Render retrieved chunks with stable citations."""
    if not results:
        return "No relevant chunks found."

    lines = ["Retrieved context (cite the chunk id when you use it):"]
    for rank, result in enumerate(results, start=1):
        chunk = result.chunk
        lines.append(
            f"\n[{rank}] {chunk.chunk_id} "
            f"(chars {chunk.start}-{chunk.end}, score {result.score:.2f})\n"
            f"{chunk.text.strip()}"
        )
    return "\n".join(lines)[:max_chars]


def simple_rag(
    text: str,
    query: str,
    chunk_size: int = 1000,
    top_k: int = 3,
) -> str:
    """Backward-compatible wrapper used by the existing search helpers."""
    if not query:
        return text[: chunk_size * top_k]
    results = retrieve(
        text,
        query,
        source="document",
        top_k=top_k,
        chunk_size=chunk_size,
        overlap=min(150, max(0, chunk_size - 1)),
    )
    if not results:
        return "No relevant chunks found."
    return "\n...[RAG]...\n".join(result.chunk.text for result in results)
