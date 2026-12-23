"""Local SQLite FTS5 RAG Knowledge Base with idempotent Markdown indexing and safe retrieval."""

from __future__ import annotations

import hashlib
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from app.db import EventRepository, create_repository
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
    used = set()

    def unique(title):
        candidate, i = title, 1
        while candidate in used:
            i += 1
            candidate = f"{title} ({i})"
        used.add(candidate)
        return candidate

    for section_title, body in sections:
        if len(body) <= _MAX_CHUNK_CHARS:
            section_title = unique(section_title)
            digest = hashlib.sha256(
                f"{source_file}\x1f{section_title}\x1f{body}".encode("utf-8")
            ).hexdigest()
            chunks.append((section_title, body, digest))
            continue

        paragraphs = [
            p[i:i+_MAX_CHUNK_CHARS]
            for raw in body.split("\n\n") if (p := raw.strip())
            for i in range(0,len(p),_MAX_CHUNK_CHARS)
        ]
        current_group: list[str] = []
        current_len = 0
        part_idx = 1

        for para in paragraphs:
            projected = current_len + len(para) + (2 if current_group else 0)
            if current_group and projected > _MAX_CHUNK_CHARS:
                content = "\n\n".join(current_group)
                titled = unique(f"{section_title} (Part {part_idx})" if part_idx > 1 else section_title)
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
            titled = unique(f"{section_title} (Part {part_idx})" if part_idx > 1 else section_title)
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
        repo: EventRepository | None = None,
        db_path: str = "data/triagepulse.db",
        embedding_provider: EmbeddingProvider | None = None,
    ) -> None:
        self.kb_dir = Path(kb_dir)
        self._owns_repo = repo is None
        self._repo = repo or create_repository(db_path)
        self.embedding_provider = embedding_provider

    @property
    def fts5_enabled(self) -> bool:
        return self._repo.fts_enabled

    def close(self) -> None:
        if self._owns_repo:
            self._repo.close()

    def _validate_workspace_id(self, workspace_id: str = "default") -> str:
        cleaned = (workspace_id or "default").strip()
        if not _VALID_WORKSPACE_RE.match(cleaned):
            raise ValueError("Invalid workspace_id for knowledge base access")
        return cleaned

    def _sync_default_disk_to_kb_docs(self) -> None:
        """Mirror top-level/nested Markdown files from self.kb_dir into 'default' kb_docs."""
        if not self.kb_dir.is_dir():
            return
        existing = {doc.filename: doc for doc in self._repo.list_kb_docs("default")}
        disk_files: set[str] = set()
        for md_path in sorted(self.kb_dir.glob("**/*.md")):
            rel_parts = md_path.relative_to(self.kb_dir).parts
            if "_workspaces" in rel_parts:
                continue
            rel_path = md_path.relative_to(self.kb_dir).as_posix()
            disk_files.add(rel_path)
            raw = md_path.read_text(encoding="utf-8")
            stat = md_path.stat()
            mtime_iso = to_utc_iso(datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc))
            prev = existing.get(rel_path)
            if prev is None or prev.content != raw:
                self._repo.upsert_kb_doc(
                    rel_path,
                    raw,
                    workspace_id="default",
                    updated_at=mtime_iso,
                    mark_db_managed=False,
                )
        for stale_name in set(existing.keys()) - disk_files:
            self._repo.delete_kb_doc(stale_name, workspace_id="default", mark_db_managed=False)

    def ensure_indexed(self, workspace_id: str = "default") -> ReindexResponse | None:
        """Seed the entire starter set before a second replica can index a partial set."""
        ws = self._validate_workspace_id(workspace_id)
        if ws == "default" and self._repo.postgres:
            with self._repo.transaction(write=False) as run:
                run("SELECT pg_advisory_xact_lock(71083225)")
                return self._ensure_indexed(ws)
        return self._ensure_indexed(ws)

    def _ensure_indexed(self, ws: str) -> ReindexResponse | None:
        if ws == "default":
            if not self._repo.list_kb_docs("default") and not self._repo.is_kb_db_managed("default"):
                self._sync_default_disk_to_kb_docs()
        count = self._repo.count_kb_chunks(workspace_id=ws)
        if count == 0 and self._repo.list_kb_docs(ws):
            return self.reindex(workspace_id=ws, sync_from_disk=False)
        return None

    def _validate_doc_filename(self, filename: str, workspace_id: str = "default") -> tuple[str, str]:
        """Validate strict `^[a-zA-Z0-9_-]+\\.md$` filename and workspace_id."""
        ws = self._validate_workspace_id(workspace_id)
        cleaned = (filename or "").strip()
        if not _VALID_DOC_FILENAME_RE.match(cleaned):
            raise ValueError(
                "Invalid KB filename: must match ^[a-zA-Z0-9_-]+\\.md$ (e.g. pricing_guide.md)"
            )
        if "/" in cleaned or "\\" in cleaned or ".." in cleaned:
            raise ValueError("Path traversal is not permitted in KB filenames")
        return ws, cleaned

    def list_docs(self, workspace_id: str = "default") -> KBDocListResponse:
        """List persisted Markdown KB documents for a workspace."""
        ws = self._validate_workspace_id(workspace_id)
        docs = self._repo.list_kb_docs(workspace_id=ws)
        items = [
            KBDocSummary(
                filename=doc.filename,
                size_bytes=doc.size_bytes,
                updated_at=doc.updated_at,
                preview=" ".join(doc.content.strip().splitlines()[:3])[:160],
            )
            for doc in docs
        ]
        return KBDocListResponse(items=items, total=len(items))

    def get_doc(self, filename: str, workspace_id: str = "default") -> KBDocDetail:
        """Read a single Markdown KB document cleanly from repository storage."""
        ws, cleaned = self._validate_doc_filename(filename, workspace_id=workspace_id)
        doc = self._repo.get_kb_doc(cleaned, workspace_id=ws)
        if doc is None:
            raise FileNotFoundError(f"KB document '{cleaned}' not found")
        return doc

    def create_doc(
        self,
        filename: str,
        content: str,
        workspace_id: str = "default",
    ) -> KBDocMutationResponse:
        """Create a new Markdown KB document in DB and automatically reindex."""
        ws, cleaned = self._validate_doc_filename(filename, workspace_id=workspace_id)
        if self._repo.get_kb_doc(cleaned, workspace_id=ws) is not None:
            raise FileExistsError(f"KB document '{cleaned}' already exists")
        saved = self._repo.upsert_kb_doc(cleaned, content, workspace_id=ws, mark_db_managed=True)
        reindex_res = self.reindex(workspace_id=ws, sync_from_disk=False)
        return KBDocMutationResponse(doc=saved, reindex=reindex_res)

    def upsert_doc(
        self,
        filename: str,
        content: str,
        workspace_id: str = "default",
    ) -> KBDocMutationResponse:
        """Create or overwrite a Markdown KB document in DB and automatically reindex."""
        ws, cleaned = self._validate_doc_filename(filename, workspace_id=workspace_id)
        saved = self._repo.upsert_kb_doc(cleaned, content, workspace_id=ws, mark_db_managed=True)
        reindex_res = self.reindex(workspace_id=ws, sync_from_disk=False)
        return KBDocMutationResponse(doc=saved, reindex=reindex_res)

    def delete_doc(self, filename: str, workspace_id: str = "default") -> KBDocDeleteResponse:
        """Delete a Markdown KB document from DB and automatically reindex."""
        ws, cleaned = self._validate_doc_filename(filename, workspace_id=workspace_id)
        deleted = self._repo.delete_kb_doc(cleaned, workspace_id=ws, mark_db_managed=True)
        if not deleted:
            raise FileNotFoundError(f"KB document '{cleaned}' not found")
        reindex_res = self.reindex(workspace_id=ws, sync_from_disk=False)
        return KBDocDeleteResponse(deleted=cleaned, reindex=reindex_res)

    def reindex(
        self,
        workspace_id: str = "default",
        *,
        sync_from_disk: bool | None = None,
    ) -> ReindexResponse:
        """
        Idempotently index Markdown KB documents from repository storage (`kb_docs`).

        For 'default' before any DB-backed doc CRUD occurs, also mirrors disk `.md` files
        when sync_from_disk is True or unset.
        """
        ws = self._validate_workspace_id(workspace_id)
        should_sync_disk = (
            sync_from_disk
            if sync_from_disk is not None
            else (ws == "default" and not self._repo.is_kb_db_managed("default"))
        )
        if ws == "default" and should_sync_disk:
            self._sync_default_disk_to_kb_docs()

        docs = self._repo.list_kb_docs(workspace_id=ws)
        desired_rows: list[tuple[str, str, str, str]] = []
        source_files: list[str] = []
        for doc in docs:
            source_files.append(doc.filename)
            for section_title, content, content_hash in chunk_markdown_document(
                doc.filename, doc.content
            ):
                desired_rows.append((doc.filename, section_title, content, content_hash))

        return self._repo.sync_kb_chunks(
            workspace_id=ws,
            desired_rows=desired_rows,
            source_files=source_files,
        )

    def retrieve(
        self,
        query: str,
        top_k: int = 3,
        workspace_id: str = "default",
    ) -> list[RetrievedChunk]:
        """
        Retrieve top-K relevant chunks scoped to workspace_id safely via repository full-text search.
        """
        if top_k <= 0:
            return []
        chunks = self._repo.retrieve_kb_chunks(
            query=query,
            top_k=top_k,
            workspace_id=workspace_id,
            candidate_multiplier=3 if self.embedding_provider else 1,
        )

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
        return self._repo.get_kb_status(
            preview_limit=preview_limit,
            workspace_id=workspace_id,
        )
