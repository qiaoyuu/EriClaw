"""ChromaDB vector store wrapper for memory retrieval."""

import logging
import uuid
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger(__name__)


@dataclass
class ChromaResult:
    id: str
    text: str
    metadata: dict
    score: float


class ChromaStore:
    """Persistence layer using ChromaDB for dense vector search."""

    def __init__(self, persist_dir: str):
        self.persist_dir = persist_dir
        self._client = None
        self._collection = None

    def _ensure_client(self):
        if self._client is not None:
            return
        try:
            import chromadb
            self._client = chromadb.PersistentClient(path=self.persist_dir)
            self._collection = self._client.get_or_create_collection(
                name="memories",
                metadata={"hnsw:space": "cosine"},
            )
            logger.info("ChromaDB initialized at %s (count=%d)", self.persist_dir, self._collection.count())
        except Exception as e:
            logger.warning("ChromaDB init failed: %s — falling back to no-op", e)
            self._client = None
            self._collection = None

    def _is_available(self) -> bool:
        self._ensure_client()
        return self._collection is not None

    def add(self, text: str, memory_id: Optional[str] = None, metadata: Optional[dict] = None) -> str:
        """Add a document to the vector store. Returns the document ID."""
        if not self._is_available():
            return memory_id or ""

        doc_id = memory_id or str(uuid.uuid4())
        meta = dict(metadata or {})
        # ChromaDB metadata values must be str/int/float/bool
        if "tags" in meta and isinstance(meta["tags"], list):
            meta["tags"] = ",".join(meta["tags"])

        self._collection.add(
            documents=[text],
            ids=[doc_id],
            metadatas=[meta],
        )
        logger.debug("Stored in ChromaDB: %s", doc_id)
        return doc_id

    def search(self, query: str, k: int = 5, filter: Optional[dict] = None) -> list[ChromaResult]:
        """Search by semantic similarity."""
        if not self._is_available():
            return []

        where = filter or None  # None = no filter in ChromaDB

        try:
            results = self._collection.query(
                query_texts=[query],
                n_results=k,
                where=where,
            )
        except Exception as e:
            logger.warning("ChromaDB query failed: %s", e)
            return []

        if not results["ids"] or not results["ids"][0]:
            return []

        output = []
        for i, doc_id in enumerate(results["ids"][0]):
            text = (results["documents"][0][i] if results["documents"] else "")
            meta = (results["metadatas"][0][i] if results["metadatas"] else {})
            score = (results["distances"][0][i] if results["distances"] else 0.0)
            # ChromaDB returns distances (lower=more similar), convert to score
            score = max(0.0, 1.0 - score)
            output.append(ChromaResult(id=doc_id, text=text, metadata=meta, score=score))

        return output

    def delete(self, doc_id: str) -> None:
        """Delete a document by ID."""
        if not self._is_available():
            return
        try:
            self._collection.delete(ids=[doc_id])
        except Exception as e:
            logger.warning("ChromaDB delete failed: %s", e)

    def count(self) -> int:
        """Total document count."""
        if not self._is_available():
            return 0
        return self._collection.count()
