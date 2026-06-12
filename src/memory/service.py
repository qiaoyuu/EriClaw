"""MemoryService — unified entry point for memory retrieval, storage, and extraction."""

import json
import logging
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

from src.memory.schema import Memory, ExtractedMemory, MEMORY_TYPES, MEMORY_SOURCES
from src.memory.chroma_store import ChromaStore
from src.memory.bm25_index import BM25Index
from src.memory.fusion import rrf_fuse

logger = logging.getLogger(__name__)


class MemoryService:
    """Orchestrates dense (ChromaDB) + sparse (BM25) retrieval with RRF fusion.

    Stores structured metadata in SQLite for filtering by type/tags.
    """

    def __init__(self, channel_dir: str):
        self.channel_dir = Path(channel_dir)
        self._mem_dir = self.channel_dir / "memories"
        self._mem_dir.mkdir(parents=True, exist_ok=True)

        # ChromaDB persist directory
        self._chroma = ChromaStore(str(self._mem_dir / "chroma"))

        # BM25 pickle path
        self._bm25 = BM25Index(str(self._mem_dir / "bm25_index.pkl"))

        # SQLite for structured metadata
        self._db_path = self._mem_dir / "meta.db"
        self._db_lock = threading.Lock()
        self._init_db()

        # Cached interests (invalidated on write)
        self._interests_cache: Optional[list[str]] = None
        self._interests_ts: float = 0
        self._interests_ttl = 10.0  # seconds

        logger.info("MemoryService initialized for %s (meta_db=%s)", channel_dir, self._db_path)

    # ── SQLite setup ─────────────────────────────────────────────

    def _get_db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_db(self):
        with self._get_db() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY,
                    type TEXT NOT NULL,
                    content TEXT NOT NULL,
                    confidence REAL DEFAULT 1.0,
                    source TEXT DEFAULT '',
                    tags TEXT DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    updated_at TEXT DEFAULT '',
                    feedback INTEGER DEFAULT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_memories_type ON memories(type);
            """)

    # ── Store ─────────────────────────────────────────────────────

    async def store(self, text: str, memory_type: str, metadata: Optional[dict] = None) -> str:
        """Store a memory entry across all backends. Returns the memory ID."""
        meta = dict(metadata or {})
        mem_id = meta.pop("id", str(uuid.uuid4()))
        now = _now_iso()
        tags = meta.pop("tags", [])
        source = meta.pop("source", "user_input")
        confidence = meta.pop("confidence", 1.0)

        if memory_type not in MEMORY_TYPES:
            logger.warning("Unknown memory type: %s", memory_type)
            memory_type = "fact"
        if source not in MEMORY_SOURCES:
            source = "user_input"

        # 1. ChromaDB vector store
        chroma_meta = {
            "type": memory_type,
            "source": source,
            "created_at": now,
            "tags": tags,
            **meta,
        }
        self._chroma.add(text, memory_id=mem_id, metadata=chroma_meta)

        # 2. BM25 keyword index
        self._bm25.add_document(mem_id, text, {"type": memory_type, "source": source})

        # 3. SQLite metadata
        with self._get_db() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO memories
                   (id, type, content, confidence, source, tags, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (mem_id, memory_type, text, confidence, source, json.dumps(tags), now, now),
            )

        # Invalidate interest cache
        self._interests_cache = None

        logger.info("Stored memory: %s [%s] — %s", mem_id, memory_type, text[:80])
        return mem_id

    async def store_conversation(self, summary: str, metadata: Optional[dict] = None) -> str:
        """Store a conversation summary (called by compaction)."""
        meta = dict(metadata or {})
        meta.setdefault("source", "compaction")
        return await self.store(summary, "conversation", meta)

    async def extract_and_store(self, conversation: list[dict], llm_complete_fn) -> list[Memory]:
        """Extract memories from conversation using LLM and store them."""
        if not conversation:
            return []

        extracted = await _extract_with_llm(conversation, llm_complete_fn)
        stored = []
        for mem in extracted:
            mem_id = await self.store(
                mem.content,
                mem.type,
                {"tags": mem.tags, "confidence": mem.confidence, "source": "extractor"},
            )
            stored.append(Memory(id=mem_id, type=mem.type, content=mem.content,
                                 confidence=mem.confidence, tags=mem.tags, source="extractor"))
        logger.info("Extracted and stored %d memories from conversation", len(stored))
        return stored

    # ── Retrieve ──────────────────────────────────────────────────

    async def retrieve(self, query: str, k: int = 5,
                       memory_types: Optional[list[str]] = None) -> list[Memory]:
        """Dual-retrieval with RRF fusion. Returns top-k Memory entries."""
        if not query.strip():
            return []

        # Dense retrieval
        dense_filter = None
        if memory_types:
            # ChromaDB where filter: only one key at top level
            if len(memory_types) == 1:
                dense_filter = {"type": memory_types[0]}
            # else: can't filter by multi-type in ChromaDB easily — get more results and filter later

        dense_raw = self._chroma.search(query, k=k * 2, filter=dense_filter)

        # Sparse retrieval
        sparse_raw = self._bm25.search(query, k=k * 2)

        # Filter by type if needed
        if memory_types and len(memory_types) > 1:
            dense_raw = [r for r in dense_raw if r.metadata.get("type") in memory_types]
            sparse_raw = [r for r in sparse_raw if r.metadata.get("type") in memory_types]

        # Build ranked ID lists for fusion
        dense_ranked = [(r.id, r.score) for r in dense_raw]
        sparse_ranked = [(r.id, r.score) for r in sparse_raw]

        # RRF fusion
        fused = rrf_fuse(dense_ranked, sparse_ranked, top_n=k)

        if not fused:
            return []

        # Hydrate with full metadata from SQLite
        fused_ids = [doc_id for doc_id, _ in fused]
        score_map = dict(fused)
        memories = self._batch_get_meta(fused_ids)
        for m in memories:
            m.score = score_map.get(m.id, 0.0)
        # Sort by score descending
        memories.sort(key=lambda x: -x.score)

        # If SQLite hydration returned fewer items, fill from ChromaDB results
        if len(memories) < len(fused_ids):
            chroma_map = {r.id: r for r in dense_raw}
            bm25_map = {r.id: r for r in sparse_raw}
            seen = {m.id for m in memories}
            for doc_id in fused_ids:
                if doc_id in seen:
                    continue
                src = chroma_map.get(doc_id) or bm25_map.get(doc_id)
                if src:
                    memories.append(Memory(
                        id=doc_id,
                        type=src.metadata.get("type", "conversation"),
                        content=src.text,
                        source=src.metadata.get("source", ""),
                        score=score_map.get(doc_id, 0.0),
                    ))
                    seen.add(doc_id)

        logger.debug("Retrieved %d memories for query '%s'", len(memories), query[:60])
        return memories

    async def get_user_interests(self) -> list[str]:
        """Get aggregated topic interests for push personalization."""
        now = time.time()
        if self._interests_cache is not None and (now - self._interests_ts) < self._interests_ttl:
            return self._interests_cache

        topics = set()
        # Get all topic_interest and preference memories
        with self._get_db() as conn:
            rows = conn.execute(
                "SELECT content, tags FROM memories WHERE type IN (?, ?) ORDER BY confidence DESC LIMIT 50",
                ("topic_interest", "preference"),
            ).fetchall()

        for row in rows:
            content = row["content"].strip()
            if content:
                topics.add(content)
            try:
                tags = json.loads(row["tags"])
                for t in tags:
                    if isinstance(t, str) and t.strip():
                        topics.add(t.strip())
            except (json.JSONDecodeError, TypeError):
                pass

        # Also extract from conversation summaries
        with self._get_db() as conn:
            conv_rows = conn.execute(
                "SELECT content FROM memories WHERE type=? ORDER BY created_at DESC LIMIT 20",
                ("conversation",),
            ).fetchall()

        # Simple keyword extraction from conversation summaries — defer to LLM later
        for row in conv_rows:
            content = row["content"]
            # Extract topic-like phrases (words with length > 1, Chinese/English)
            for word in content.split():
                word = word.strip("，。！？、；：""''（）()[]【】").strip()
                if len(word) > 1 and not word.startswith(("#", "@", "http")):
                    topics.add(word)

        result = list(topics)[:20]
        self._interests_cache = result
        self._interests_ts = now
        return result

    # ── Feedback ──────────────────────────────────────────────────

    async def record_feedback(self, memory_id: str, feedback: bool) -> None:
        """Record user feedback on a memory."""
        with self._get_db() as conn:
            conn.execute(
                "UPDATE memories SET feedback=? WHERE id=?",
                (1 if feedback else 0, memory_id),
            )
        self._interests_cache = None
        logger.info("Recorded feedback for memory %s: %s", memory_id, feedback)

    # ── Convenience ───────────────────────────────────────────────

    async def handle_tool(self, args: dict) -> str:
        """Handle memory tool calls from the Agent."""
        action = args.get("action", "query")
        content = args.get("content", "")

        if action == "query":
            results = await self.retrieve(content, k=5)
            if not results:
                return "暂无相关记忆。"
            lines = [f"[{m.type}] {m.content} (置信度: {m.confidence:.1f})" for m in results]
            return "相关记忆：\n" + "\n".join(lines)

        elif action == "store":
            mem_type = args.get("type", "fact")
            mem_id = await self.store(content, mem_type, {"source": "tool"})
            return f"已记录：{content[:100]}"

        return "未知操作。支持的操作: query, store"

    def flush(self) -> None:
        """Persist BM25 index to disk."""
        self._bm25.flush()

    # ── Internal ──────────────────────────────────────────────────

    def _batch_get_meta(self, ids: list[str]) -> list[Memory]:
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        with self._get_db() as conn:
            rows = conn.execute(
                f"SELECT * FROM memories WHERE id IN ({placeholders})",
                ids,
            ).fetchall()
        result = []
        for row in rows:
            try:
                tags = json.loads(row["tags"]) if isinstance(row["tags"], str) else []
            except (json.JSONDecodeError, TypeError):
                tags = []
            result.append(Memory(
                id=row["id"],
                type=row["type"],
                content=row["content"],
                confidence=row["confidence"],
                source=row["source"],
                tags=tags,
                created_at=row["created_at"],
                updated_at=row["updated_at"] or "",
            ))
        return result


# ── LLM extraction (module-level to keep service clean) ──────────

EXTRACT_PROMPT = """从以下对话中提取关于用户的重要记忆信息，以 JSON 格式返回。

对话：
{conversation}

提取规则：
1. preference: 用户明确表达的喜好或厌恶（如"我喜欢Python"、"我不喜欢早起"）
2. fact: 用户的个人事实信息（如职业、生活习惯、家庭成员、住址等）
3. topic_interest: 用户表现出兴趣的话题（如"最近在研究大模型"、"对AI编程感兴趣"）

要求：
- 每条记忆简洁明确，一句话
- confidence 根据表达确定程度给出 0.0-1.0 之间的值
- tags 是从中提取的关键词数组
- 如果没有可提取的内容，返回空的 memories 数组

返回格式（必须是合法 JSON）：
{{"memories": [
    {{"type": "preference", "content": "...", "confidence": 0.9, "tags": ["..."]}},
    {{"type": "fact", "content": "...", "confidence": 0.95, "tags": ["..."]}},
    {{"type": "topic_interest", "content": "...", "confidence": 0.8, "tags": ["..."]}}
]}}"""


async def _extract_with_llm(conversation: list[dict], llm_complete_fn) -> list[ExtractedMemory]:
    """Call LLM to extract structured memories from conversation."""
    try:
        # Format conversation
        lines = []
        for msg in conversation[-10:]:  # last 10 messages
            role = msg.get("role", "unknown")
            content = msg.get("content", "")
            if isinstance(content, list):
                texts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
                content = " ".join(texts)
            if content:
                lines.append(f"[{role}]: {content[:500]}")

        conv_text = "\n".join(lines)
        if not conv_text.strip():
            return []

        prompt = EXTRACT_PROMPT.format(conversation=conv_text)
        response = await llm_complete_fn(prompt)

        # Parse JSON from response
        result = _parse_json_response(response)
        memories = result.get("memories", []) if result else []

        extracted = []
        for m in memories:
            if m.get("type") in MEMORY_TYPES and m.get("content"):
                extracted.append(ExtractedMemory(
                    type=m["type"],
                    content=m["content"],
                    confidence=float(m.get("confidence", 0.8)),
                    tags=m.get("tags", []),
                ))
        return extracted

    except Exception as e:
        logger.warning("Memory extraction failed: %s", e)
        return []


def _parse_json_response(response: str) -> Optional[dict]:
    """Extract JSON from LLM response, handling markdown fences."""
    import re
    # Try to find JSON block
    json_match = re.search(r'```(?:json)?\s*(\{.*?\})\s*```', response, re.DOTALL)
    if json_match:
        response = json_match.group(1)

    # Clean up
    response = response.strip()
    if response.startswith("```"):
        response = response.split("\n", 1)[-1]
        response = response.rsplit("```", 1)[0]
        response = response.strip()

    try:
        return json.loads(response)
    except json.JSONDecodeError:
        logger.warning("Failed to parse LLM extraction result: %s", response[:200])
        return None


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
