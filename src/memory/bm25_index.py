"""BM25 keyword index for sparse retrieval, complementing dense vector search."""

import logging
import pickle
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


@dataclass
class BM25Result:
    id: str
    text: str
    score: float
    metadata: dict


class BM25Index:
    """Keyword-based retrieval index using BM25.

    Persists to disk via pickle. Supports incremental document addition
    via lazy rebuild.
    """

    def __init__(self, index_path: str):
        self.index_path = Path(index_path)
        self._corpus: list[str] = []  # raw texts
        self._ids: list[str] = []
        self._metadatas: list[dict] = []
        self._bm25 = None
        self._dirty = False

        if self.index_path.exists():
            self._load()

    def _load(self):
        try:
            with open(self.index_path, "rb") as f:
                data = pickle.load(f)
            self._corpus = data.get("corpus", [])
            self._ids = data.get("ids", [])
            self._metadatas = data.get("metadatas", [])
            self._bm25 = None  # will rebuild on first search
            logger.info("BM25 index loaded from %s (%d docs)", self.index_path, len(self._ids))
        except Exception as e:
            logger.warning("Failed to load BM25 index: %s — starting fresh", e)
            self._corpus = []
            self._ids = []
            self._metadatas = []
            self._bm25 = None

    def _save(self):
        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "corpus": self._corpus,
            "ids": self._ids,
            "metadatas": self._metadatas,
        }
        with open(self.index_path, "wb") as f:
            pickle.dump(data, f)
        self._dirty = False
        logger.debug("BM25 index saved (%d docs)", len(self._ids))

    def _rebuild(self):
        """Build or rebuild the BM25 model from current corpus."""
        if not self._corpus:
            self._bm25 = None
            return
        try:
            from rank_bm25 import BM25Okapi
            tokenized = [doc.split() for doc in self._corpus]
            self._bm25 = BM25Okapi(tokenized)
        except Exception as e:
            logger.warning("BM25 rebuild failed: %s", e)
            self._bm25 = None

    def add_document(self, doc_id: str, text: str, metadata: Optional[dict] = None) -> None:
        """Add a document to the index (lazy — rebuilds on next search)."""
        self._ids.append(doc_id)
        self._corpus.append(text)
        self._metadatas.append(metadata or {})
        self._bm25 = None  # mark for rebuild
        self._dirty = True

    def add_documents(self, docs: list[tuple[str, str, Optional[dict]]]) -> None:
        """Batch add (doc_id, text, metadata) tuples."""
        for doc_id, text, metadata in docs:
            self._ids.append(doc_id)
            self._corpus.append(text)
            self._metadatas.append(metadata or {})
        self._bm25 = None
        self._dirty = True

    def search(self, query: str, k: int = 5) -> list[BM25Result]:
        """Search by BM25 keyword relevance."""
        if not query.strip() or not self._corpus:
            return []

        if self._bm25 is None:
            self._rebuild()
        if self._bm25 is None:
            return []

        tokenized_query = query.split()
        scores = self._bm25.get_scores(tokenized_query)

        # Pair id with score, sort descending
        scored = list(zip(self._ids, scores, self._corpus, self._metadatas))
        scored.sort(key=lambda x: -x[1])

        # Filter zero-score results
        results = [
            BM25Result(id=rid, text=txt, score=sc, metadata=meta)
            for rid, sc, txt, meta in scored
            if sc > 0
        ]

        result = results[:k]
        logger.debug("BM25 search '%s' → %d results (from %d docs)", query, len(result), len(self._corpus))
        return result

    def flush(self) -> None:
        """Persist index to disk if dirty."""
        if self._dirty:
            self._save()

    def remove(self, doc_id: str) -> bool:
        """Remove a document by ID. Returns True if found and removed."""
        try:
            idx = self._ids.index(doc_id)
            self._ids.pop(idx)
            self._corpus.pop(idx)
            self._metadatas.pop(idx)
            self._bm25 = None
            self._dirty = True
            return True
        except ValueError:
            return False

    def __len__(self) -> int:
        return len(self._ids)

    def __del__(self):
        if self._dirty:
            try:
                self._save()
            except Exception:
                pass
