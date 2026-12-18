"""Local SQLite FTS5 RAG Knowledge Base with idempotent Markdown indexing and safe retrieval."""

from __future__ import annotations

import hashlib
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from app.db import (
    SQLiteEventRepository,
    build_safe_fts5_match_expr,
    sanitize_fts5_tokens,
)
from app.models import (
    KBDocDeleteResponse,
    KBDocDetail,
    KBDocListResponse,
    KBDocMutationResponse,
    KBDocSummary,
    KnowledgeBaseStatusResponse,
    ReindexResponse,
    RetrievedChunk,
    to_utc_iso,
    utc_now_iso,
)

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_VALID_DOC_FILENAME_RE = re.compile(r"^[a-zA-Z0-9_-]+\.md$")
_VALID_WORKSPACE_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_MAX_CHUNK_CHARS = 900


class EmbeddingProvider(Protocol):
    """Optional pluggable embedding provider hook for dense vector reranking."""

    def embed(self, text: str) -> list[float]:
        """Return dense embedding vector for text."""


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def chunk_markdown_document(source_file: str, markdown_text: str) -> list[tuple[str, str, str]]:
    """
    Split a Markdown document by headings and paragraphs into (section_title, content, content_hash).
    """
    lines = markdown_text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    default_title = Path(source_file).stem.replace("_", " ").title()
    current_title = default_title
    buffer: list[str] = []
    sections: list[tuple[str, str]] = []

    for line in lines:
        m = _HEADING_RE.match(line)
        if m:
            body = "\n".join(buffer).strip()
            if body:
                sections.append((current_title, body))
            current_title = m.group(2).strip()
            buffer = []
        else:
            buffer.append(line)

    tail = "\n".join(buffer).strip()
    if tail:
        sections.append((current_title, tail))

    chunks: list[tuple[str, str, str]] = []
    for section_title, body in sections:
        if len(body) <= _MAX_CHUNK_CHARS:
            digest = hashlib.sha256(
                f"{source_file}\x1f{section_title}\x1f{body}".encode("utf-8")
            ).hexdigest()
            chunks.append((section_title, body, digest))
            continue

        paragraphs = [p.strip() for p in body.split("\n\n") if p.strip()]
        current_group: list[str] = []
        current_len = 0
        part_idx = 1

        for para in paragraphs:
            projected = current_len + len(para) + (2 if current_group else 0)
            if current_group and projected > _MAX_CHUNK_CHARS:
                content = "\n\n".join(current_group)
                titled = f"{section_title} (Part {part_idx})" if part_idx > 1 else section_title
                digest = hashlib.sha256(
                    f"{source_file}\x1f{titled}\x1f{content}".encode("utf-8")
                ).hexdigest()
                chunks.append((titled, content, digest))
                part_idx += 1
                current_group = [para]
                current_len = len(para)
            else:
                current_group.append(para)
                current_len = projected

        if current_group:
            content = "\n\n".join(current_group)
            titled = f"{section_title} (Part {part_idx})" if part_idx > 1 else section_title
            digest = hashlib.sha256(
                f"{source_file}\x1f{titled}\x1f{content}".encode("utf-8")
            ).hexdigest()
            chunks.append((titled, content, digest))

    return chunks


class KnowledgeBaseIndex:
    """SQLite FTS5 BM25 knowledge base indexer and retriever with graceful fallback."""

    def __init__(
        self,
        kb_dir: str | Path = "knowledge_base",
        repo: SQLiteEventRepository | None = None,
        db_path: str = "data/triagepulse.db",
        embedding_provider: EmbeddingProvider | None = None,
    ) -> None:
        self.kb_dir = Path(kb_dir)
        self._owns_repo = repo is None
        self._repo = repo or SQLiteEventRepository(db_path)
        self.embedding_provider = embedding_provider

    @property
    def fts5_enabled(self) -> bool:
        return self._repo.fts5_enabled

    def close(self) -> None:
        if self._owns_repo:
            self._repo.close()

    def _kb_dir_for_workspace(self, workspace_id: str = "default") -> Path:
        cleaned = (workspace_id or "default").strip()
        if not _VALID_WORKSPACE_RE.match(cleaned):
            raise ValueError("Invalid workspace_id for knowledge base access")
        if cleaned == "default":
            return self.kb_dir
        base = self.kb_dir.resolve()
        ws_dir = (base / "_workspaces" / cleaned).resolve()
        if ws_dir.parent.parent != base or ws_dir.name != cleaned:
            raise ValueError("Invalid workspace knowledge base path")
        return ws_dir

    def ensure_indexed(self, workspace_id: str = "default") -> ReindexResponse | None:
        """Automatically index workspace KB directory on startup if kb_chunks is empty."""
        target_dir = self._kb_dir_for_workspace(workspace_id)
        with self._repo._lock:
            row = self._repo._conn.execute(
                "SELECT COUNT(*) AS cnt FROM kb_chunks WHERE workspace_id = ?",
                (workspace_id,),
            ).fetchone()
            count = int(row["cnt"]) if row else 0
        if count == 0 and target_dir.is_dir():
            return self.reindex(workspace_id=workspace_id)
        return None

    def _resolve_safe_doc_path(
        self,
        filename: str,
        workspace_id: str = "default",
    ) -> tuple[str, Path]:
        """Validate strict `^[a-zA-Z0-9_-]+\\.md$` filename and workspace kb_dir containment."""
        cleaned = (filename or "").strip()
        if not _VALID_DOC_FILENAME_RE.match(cleaned):
            raise ValueError(
                "Invalid KB filename: must match ^[a-zA-Z0-9_-]+\\.md$ (e.g. pricing_guide.md)"
            )
        base_dir = self._kb_dir_for_workspace(workspace_id).resolve()
        target = (base_dir / cleaned).resolve()
        if target.parent != base_dir or target.name != cleaned:
            raise ValueError("Path traversal is not permitted in KB filenames")
        return cleaned, target

    def list_docs(self, workspace_id: str = "default") -> KBDocListResponse:
        """List editable Markdown files in the workspace's KB directory."""
        target_dir = self._kb_dir_for_workspace(workspace_id)
        items: list[KBDocSummary] = []
        if target_dir.is_dir():
            for md_path in sorted(target_dir.iterdir(), key=lambda p: p.name.lower()):
                if not md_path.is_file() or not _VALID_DOC_FILENAME_RE.match(md_path.name):
                    continue
                stat = md_path.stat()
                text = md_path.read_text(encoding="utf-8")
                updated = to_utc_iso(datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc))
                preview = " ".join(text.strip().splitlines()[:3])[:160]
                items.append(
                    KBDocSummary(
                        filename=md_path.name,
                        size_bytes=stat.st_size,
                        updated_at=updated,
                        preview=preview,
                    )
                )
        return KBDocListResponse(items=items, total=len(items))

    def get_doc(self, filename: str, workspace_id: str = "default") -> KBDocDetail:
        """Read a single Markdown KB document safely within a workspace."""
        cleaned, target = self._resolve_safe_doc_path(filename, workspace_id=workspace_id)
        if not target.is_file():
            raise FileNotFoundError(f"KB document '{cleaned}' not found")
        stat = target.stat()
        updated = to_utc_iso(datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc))
        return KBDocDetail(
            filename=cleaned,
            content=target.read_text(encoding="utf-8"),
            size_bytes=stat.st_size,
            updated_at=updated,
        )

    def create_doc(
        self,
        filename: str,
        content: str,
        workspace_id: str = "default",
    ) -> KBDocMutationResponse:
        """Create a new Markdown KB document and automatically reindex."""
        cleaned, target = self._resolve_safe_doc_path(filename, workspace_id=workspace_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            raise FileExistsError(f"KB document '{cleaned}' already exists")
        target.write_text(content, encoding="utf-8")
        reindex_res = self.reindex(workspace_id=workspace_id)
        return KBDocMutationResponse(
            doc=self.get_doc(cleaned, workspace_id=workspace_id),
            reindex=reindex_res,
        )

    def upsert_doc(
        self,
        filename: str,
        content: str,
        workspace_id: str = "default",
    ) -> KBDocMutationResponse:
        """Create or overwrite a Markdown KB document and automatically reindex."""
        cleaned, target = self._resolve_safe_doc_path(filename, workspace_id=workspace_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        reindex_res = self.reindex(workspace_id=workspace_id)
        return KBDocMutationResponse(
            doc=self.get_doc(cleaned, workspace_id=workspace_id),
            reindex=reindex_res,
        )

    def delete_doc(self, filename: str, workspace_id: str = "default") -> KBDocDeleteResponse:
        """Delete a Markdown KB document and automatically reindex."""
        cleaned, target = self._resolve_safe_doc_path(filename, workspace_id=workspace_id)
        if not target.is_file():
            raise FileNotFoundError(f"KB document '{cleaned}' not found")
        target.unlink()
        reindex_res = self.reindex(workspace_id=workspace_id)
        return KBDocDeleteResponse(deleted=cleaned, reindex=reindex_res)

    def reindex(self, workspace_id: str = "default") -> ReindexResponse:
        """
        Idempotently scan Markdown files in workspace KB dir and sync changed/added/deleted chunks.
        """
        target_dir = self._kb_dir_for_workspace(workspace_id)
        now = utc_now_iso()
        desired_rows: list[tuple[str, str, str, str]] = []
        source_files: list[str] = []

        if target_dir.is_dir():
            for md_path in sorted(target_dir.glob("**/*.md")):
                rel_parts = md_path.relative_to(target_dir).parts
                if "_workspaces" in rel_parts:
                    continue
                rel_path = md_path.relative_to(target_dir).as_posix()
                source_files.append(rel_path)
                raw = md_path.read_text(encoding="utf-8")
                for section_title, content, content_hash in chunk_markdown_document(rel_path, raw):
                    desired_rows.append((rel_path, section_title, content, content_hash))

        added = 0
        updated = 0
        removed = 0
        unchanged = 0

        with self._repo._lock:
            with self._repo._conn:
                existing = self._repo._conn.execute(
                    """
                    SELECT id, source_file, section_title, content_hash
                    FROM kb_chunks
                    WHERE workspace_id = ?
                    """,
                    (workspace_id,),
                ).fetchall()
                existing_by_key: dict[tuple[str, str], tuple[int, str]] = {}
                duplicates_to_delete: list[int] = []

                for r in existing:
                    key = (str(r["source_file"]), str(r["section_title"]))
                    row_id = int(r["id"])
                    if key in existing_by_key:
                        duplicates_to_delete.append(row_id)
                    else:
                        existing_by_key[key] = (row_id, str(r["content_hash"]))

                for dup_id in duplicates_to_delete:
                    self._delete_chunk_locked(dup_id)
                    removed += 1

                desired_keys: set[tuple[str, str]] = set()
                for src, sec, content, content_hash in desired_rows:
                    key = (src, sec)
                    desired_keys.add(key)
                    if key in existing_by_key:
                        row_id, old_hash = existing_by_key[key]
                        if old_hash == content_hash:
                            unchanged += 1
                            continue
                        self._repo._conn.execute(
                            """
                            UPDATE kb_chunks
                            SET content = ?, content_hash = ?, updated_at = ?
                            WHERE id = ? AND workspace_id = ?
                            """,
                            (content, content_hash, now, row_id, workspace_id),
                        )
                        if self._repo.fts5_enabled:
                            self._repo._conn.execute(
                                "DELETE FROM kb_chunks_fts WHERE rowid = ?",
                                (row_id,),
                            )
                            self._repo._conn.execute(
                                """
                                INSERT INTO kb_chunks_fts (rowid, source_file, section_title, content)
                                VALUES (?, ?, ?, ?)
                                """,
                                (row_id, src, sec, content),
                            )
                        updated += 1
                    else:
                        cursor = self._repo._conn.execute(
                            """
                            INSERT INTO kb_chunks (
                                workspace_id, source_file, section_title, content,
                                content_hash, created_at, updated_at
                            )
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            (workspace_id, src, sec, content, content_hash, now, now),
                        )
                        new_id = int(cursor.lastrowid)
                        if self._repo.fts5_enabled:
                            self._repo._conn.execute(
                                """
                                INSERT INTO kb_chunks_fts (rowid, source_file, section_title, content)
                                VALUES (?, ?, ?, ?)
                                """,
                                (new_id, src, sec, content),
                            )
                        added += 1

                for key, (row_id, _) in existing_by_key.items():
                    if key not in desired_keys:
                        self._delete_chunk_locked(row_id)
                        removed += 1

                total_row = self._repo._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM kb_chunks WHERE workspace_id = ?",
                    (workspace_id,),
                ).fetchone()
                total_chunks = int(total_row["cnt"]) if total_row else 0

        return ReindexResponse(
            added=added,
            updated=updated,
            removed=removed,
            unchanged=unchanged,
            total_chunks=total_chunks,
            source_files=source_files,
        )

    def _delete_chunk_locked(self, row_id: int) -> None:
        self._repo._conn.execute("DELETE FROM kb_chunks WHERE id = ?", (row_id,))
        if self._repo.fts5_enabled:
            self._repo._conn.execute("DELETE FROM kb_chunks_fts WHERE rowid = ?", (row_id,))

    def retrieve(
        self,
        query: str,
        top_k: int = 3,
        workspace_id: str = "default",
    ) -> list[RetrievedChunk]:
        """
        Retrieve top-K relevant chunks scoped to workspace_id safely using FTS5 BM25.
        """
        if top_k <= 0:
            return []
        tokens = sanitize_fts5_tokens(query)
        if not tokens:
            return []

        chunks: list[RetrievedChunk] = []
        with self._repo._lock:
            if self._repo.fts5_enabled:
                match_expr = build_safe_fts5_match_expr(tokens)
                rows = self._repo._conn.execute(
                    """
                    SELECT k.*, bm25(kb_chunks_fts, 1.0, 2.0, 1.0) AS rank_score
                    FROM kb_chunks_fts fts
                    JOIN kb_chunks k ON k.id = fts.rowid
                    WHERE kb_chunks_fts MATCH ? AND k.workspace_id = ?
                    ORDER BY rank_score ASC, k.id ASC
                    LIMIT ?
                    """,
                    (
                        match_expr,
                        workspace_id,
                        max(top_k, top_k * 3) if self.embedding_provider else top_k,
                    ),
                ).fetchall()
                for r in rows:
                    score = round(max(0.0001, -float(r["rank_score"])), 4)
                    src = str(r["source_file"])
                    sec = str(r["section_title"])
                    chunks.append(
                        RetrievedChunk(
                            chunk_id=int(r["id"]),
                            workspace_id=str(r["workspace_id"] or "default"),
                            source_file=src,
                            section_title=sec,
                            content=str(r["content"]),
                            content_hash=str(r["content_hash"]),
                            score=score,
                            citation=f"{src}#{sec}",
                        )
                    )
            else:
                all_rows = self._repo._conn.execute(
                    "SELECT * FROM kb_chunks WHERE workspace_id = ? ORDER BY id ASC",
                    (workspace_id,),
                ).fetchall()
                scored: list[tuple[float, RetrievedChunk]] = []
                for r in all_rows:
                    src = str(r["source_file"])
                    sec = str(r["section_title"])
                    content = str(r["content"])
                    sec_low = sec.lower()
                    body_low = content.lower()
                    score_val = sum(
                        (2.0 if tok in sec_low else 0.0) + (1.0 if tok in body_low else 0.0)
                        for tok in tokens
                    )
                    if score_val > 0.0:
                        scored.append(
                            (
                                score_val,
                                RetrievedChunk(
                                    chunk_id=int(r["id"]),
                                    workspace_id=str(r["workspace_id"] or "default"),
                                    source_file=src,
                                    section_title=sec,
                                    content=content,
                                    content_hash=str(r["content_hash"]),
                                    score=round(score_val, 4),
                                    citation=f"{src}#{sec}",
                                ),
                            )
                        )
                scored.sort(key=lambda item: item[0], reverse=True)
                chunks = [item[1] for item in scored[:top_k]]

        if self.embedding_provider and chunks:
            q_vec = self.embedding_provider.embed(query)
            reranked: list[RetrievedChunk] = []
            for ch in chunks:
                c_vec = self.embedding_provider.embed(f"{ch.section_title}\n{ch.content}")
                sim = max(0.0, _cosine_similarity(q_vec, c_vec))
                blended = round(ch.score * 0.5 + sim * 10.0, 4)
                reranked.append(ch.model_copy(update={"score": blended}))
            reranked.sort(key=lambda c: c.score, reverse=True)
            return reranked[:top_k]

        return chunks[:top_k]

    def get_status(
        self,
        preview_limit: int = 50,
        workspace_id: str = "default",
    ) -> KnowledgeBaseStatusResponse:
        with self._repo._lock:
            total_row = self._repo._conn.execute(
                "SELECT COUNT(*) AS cnt FROM kb_chunks WHERE workspace_id = ?",
                (workspace_id,),
            ).fetchone()
            chunk_count = int(total_row["cnt"]) if total_row else 0
            files = [
                str(r["source_file"])
                for r in self._repo._conn.execute(
                    """
                    SELECT DISTINCT source_file
                    FROM kb_chunks
                    WHERE workspace_id = ?
                    ORDER BY source_file ASC
                    """,
                    (workspace_id,),
                ).fetchall()
            ]
            rows = self._repo._conn.execute(
                """
                SELECT * FROM kb_chunks
                WHERE workspace_id = ?
                ORDER BY source_file ASC, id ASC
                LIMIT ?
                """,
                (workspace_id, preview_limit),
            ).fetchall()

        chunks = [
            RetrievedChunk(
                chunk_id=int(r["id"]),
                workspace_id=str(r["workspace_id"] or "default"),
                source_file=str(r["source_file"]),
                section_title=str(r["section_title"]),
                content=str(r["content"]),
                content_hash=str(r["content_hash"]),
                score=1.0,
                citation=f"{r['source_file']}#{r['section_title']}",
            )
            for r in rows
        ]
        return KnowledgeBaseStatusResponse(
            chunk_count=chunk_count,
            source_files=files,
            fts5_enabled=self._repo.fts5_enabled,
            chunks=chunks,
        )
