from typing import Any

from app.services.rag.hybrid_search import tokenize_legal_text


class LegalReranker:
    """Deterministic lexical heuristic over RRF rank; not a cross-encoder."""

    @staticmethod
    def rerank(query: str, candidates: list[dict[str, Any]], top_n: int = 6) -> list[dict[str, Any]]:
        if not candidates or top_n <= 0:
            return []
        query_tokens = tokenize_legal_text(query)
        query_terms = set(query_tokens)
        # Ignore common connective words so frequent terms do not dominate.
        stop_words = {"the", "and", "for", "with", "from", "under", "this", "that", "shall", "must", "agreement"}
        informative = {term for term in query_terms if term not in stop_words and len(term) > 1}
        scored: list[tuple[float, int, dict[str, Any]]] = []
        for original_rank, candidate in enumerate(candidates):
            content = candidate.get("content") or ""
            doc_tokens = set(tokenize_legal_text(content))
            matches = informative & doc_tokens
            coverage = len(matches) / max(1, len(informative))
            # Exact identifier matches (e.g. Section 73 or 12.3) get a modest
            # boost, while plain single tokens get only coverage weighting.
            legal_ids = {term for term in informative if any(ch.isdigit() for ch in term)}
            id_matches = legal_ids & doc_tokens
            rrf = float(candidate.get("rrf_score", 0.0) or 0.0)
            score = rrf * (1.0 + 0.6 * coverage + 0.35 * len(id_matches))
            scored.append((score, original_rank, {**candidate, "rerank_score": round(score, 6)}))
        scored.sort(key=lambda entry: (-entry[0], entry[1], str(entry[2].get("chunk_id", ""))))
        return [entry[2] for entry in scored[:top_n]]


legal_reranker = LegalReranker()
