"""TF-IDF + keyword hybrid RAG retriever with source citations."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

from app.core.telemetry import Timer, telemetry
from app.rag.knowledge_base import POLAR_KNOWLEDGE_DOCS


@dataclass
class RetrievedChunk:
    """A single RAG search hit with citation metadata."""

    doc_id: str
    title: str
    source: str
    score: float
    content: str


class PolarRAGRetriever:
    """In-memory TF-IDF retriever over polar logistics SOPs and regulations."""

    def __init__(self, docs: list[dict[str, str]] | None = None) -> None:
        self.docs = docs or POLAR_KNOWLEDGE_DOCS
        corpus = [f"{d['title']} {d['source']} {d['content']}" for d in self.docs]
        self._vectorizer = TfidfVectorizer(stop_words="english", ngram_range=(1, 2))
        self._matrix = self._vectorizer.fit_transform(corpus)

    def retrieve(self, query: str, top_k: int = 2) -> list[RetrievedChunk]:
        """Retrieve top_k most relevant SOP documents for a query."""
        with Timer() as timer:
            q_vec = self._vectorizer.transform([query])
            sims = cosine_similarity(q_vec, self._matrix).flatten()
            ranked_indices = sims.argsort()[::-1][:top_k]

            results: list[RetrievedChunk] = []
            for idx in ranked_indices:
                doc = self.docs[int(idx)]
                score = float(sims[int(idx)])
                results.append(
                    RetrievedChunk(
                        doc_id=doc["id"],
                        title=doc["title"],
                        source=doc["source"],
                        score=round(score, 4),
                        content=doc["content"],
                    )
                )
        telemetry.record_tool("rag_retrieve", timer.elapsed_ms)
        return results

    def retrieve_as_context(self, query: str, top_k: int = 2) -> tuple[str, list[str]]:
        """Return formatted context string and list of citation labels."""
        hits = self.retrieve(query, top_k=top_k)
        lines: list[str] = []
        citations: list[str] = []
        for hit in hits:
            citation = f"[{hit.doc_id}: {hit.source}]"
            citations.append(citation)
            lines.append(f"{citation} {hit.title}: {hit.content}")
        return "\n".join(lines), citations


rag_retriever = PolarRAGRetriever()
