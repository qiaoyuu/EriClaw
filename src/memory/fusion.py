"""RRF (Reciprocal Rank Fusion) for merging dense and sparse retrieval results."""

import logging

logger = logging.getLogger(__name__)


def rrf_fuse(
    dense_results: list[tuple[str, float]],
    sparse_results: list[tuple[str, float]],
    *,
    k: int = 60,
    top_n: int = 5,
) -> list[tuple[str, float]]:
    """Fuse two ranked result lists using RRF.

    RRF score = Σ(1 / (k + rank_i)) for each document appearing in either list.

    Args:
        dense_results: List of (doc_id, score) from dense retrieval, ordered by rank.
        sparse_results: List of (doc_id, score) from sparse retrieval, ordered by rank.
        k: RRF constant (default 60).
        top_n: Number of top results to return.

    Returns:
        List of (doc_id, fused_score) sorted by fused score descending.
    """
    if not dense_results and not sparse_results:
        return []

    # Build rank mapping
    fused: dict[str, float] = {}

    for rank, (doc_id, _) in enumerate(dense_results):
        fused[doc_id] = fused.get(doc_id, 0.0) + 1.0 / (k + rank + 1)

    for rank, (doc_id, _) in enumerate(sparse_results):
        fused[doc_id] = fused.get(doc_id, 0.0) + 1.0 / (k + rank + 1)

    # Sort by fused score descending
    sorted_items = sorted(fused.items(), key=lambda x: -x[1])

    result = sorted_items[:top_n]
    logger.debug("RRF fused %d dense + %d sparse → %d results",
                 len(dense_results), len(sparse_results), len(result))
    return result
