"""Pre-triage context enrichment: KB retrieval, sender/domain memory, and feedback examples."""

from __future__ import annotations

from app.db import EventRepository
from app.models import EnrichedContext, IntakeEventRequest
from app.rag import KnowledgeBaseIndex


class ContextEnricher:
    """Assembles KB snippets, sender/corporate-domain history, and human feedback examples."""

    def __init__(
        self,
        repo: EventRepository,
        kb_index: KnowledgeBaseIndex | None = None,
        rag_top_k: int = 3,
        feedback_top_k: int = 2,
    ) -> None:
        self.repo = repo
        self.kb_index = kb_index
        self.rag_top_k = max(0, rag_top_k)
        self.feedback_top_k = max(0, feedback_top_k)

    def enrich(
        self,
        intake: IntakeEventRequest,
        current_event_id: str | None = None,
        workspace_id: str = "default",
    ) -> EnrichedContext:
        """Build EnrichedContext prior to calling the LLM triager."""
        query_text = f"{intake.subject or ''}\n{intake.body}".strip()
        kb_chunks = (
            self.kb_index.retrieve(
                query_text,
                top_k=self.rag_top_k,
                workspace_id=workspace_id,
            )
            if self.kb_index and self.rag_top_k > 0
            else []
        )
        sender_history = self.repo.get_sender_history(
            intake.sender_email,
            exclude_event_id=current_event_id,
            limit=3,
            workspace_id=workspace_id,
        )
        feedback_examples = (
            self.repo.search_feedback_examples(
                query_text,
                top_k=self.feedback_top_k,
                workspace_id=workspace_id,
            )
            if self.feedback_top_k > 0
            else []
        )
        return EnrichedContext(
            kb_chunks=kb_chunks,
            sender_history=sender_history,
            feedback_examples=feedback_examples,
        )
