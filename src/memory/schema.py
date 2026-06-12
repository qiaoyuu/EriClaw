"""Memory data models."""

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class Memory:
    """A single memory entry with retrieval metadata."""
    id: str
    type: str  # preference | fact | topic_interest | conversation | feedback
    content: str
    confidence: float = 1.0
    source: str = ""
    tags: list[str] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""
    score: float = 0.0  # RRF fusion score, set after retrieval

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "type": self.type,
            "content": self.content,
            "confidence": self.confidence,
            "source": self.source,
            "tags": self.tags,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "score": self.score,
        }

    @staticmethod
    def from_dict(d: dict) -> "Memory":
        return Memory(
            id=d.get("id", ""),
            type=d.get("type", ""),
            content=d.get("content", ""),
            confidence=d.get("confidence", 1.0),
            source=d.get("source", ""),
            tags=d.get("tags", []),
            created_at=d.get("created_at", ""),
            updated_at=d.get("updated_at", ""),
            score=d.get("score", 0.0),
        )


@dataclass
class ExtractedMemory:
    """A memory extracted from conversation by LLM."""
    type: str  # preference | fact | topic_interest
    content: str
    confidence: float
    tags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "type": self.type,
            "content": self.content,
            "confidence": self.confidence,
            "tags": self.tags,
        }


MEMORY_TYPES = frozenset({"preference", "fact", "topic_interest", "conversation", "feedback"})
MEMORY_SOURCES = frozenset({"compaction", "extractor", "user_input", "tool", "feedback"})
