"""Memory module — hybrid retrieval system with BM25 + Dense + RRF.

Also re-exports the original MemoryManager from memory_manager.py for backward compatibility.
"""

from src.memory.service import MemoryService
from src.memory.schema import Memory, ExtractedMemory
from src.memory.chroma_store import ChromaStore
from src.memory.bm25_index import BM25Index
from src.memory.fusion import rrf_fuse
from src.memory.memory_manager import MemoryManager

__all__ = [
    "MemoryService",
    "MemoryManager",
    "Memory",
    "ExtractedMemory",
    "ChromaStore",
    "BM25Index",
    "rrf_fuse",
]
