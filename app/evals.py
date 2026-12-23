"""Automated LLM & RAG evaluation harness against the golden dataset."""

from __future__ import annotations

import json
import math
import statistics
from pathlib import Path

from pydantic import BaseModel, Field

from app.config import Settings
from app.context import ContextEnricher
from app.db import SQLiteEventRepository
from app.models import ALL_INTENTS, IntakeEventRequest, IntentType, PriorityType
from app.rag import KnowledgeBaseIndex
from app.triage import LLMProvider, Triager, build_llm_provider


class GoldenCase(BaseModel):
    """Single golden evaluation test case loaded from evals/golden_dataset.json."""

    id: str
    category: str
    input: IntakeEventRequest
    expected_intent: IntentType
    expected_priority: PriorityType
    must_require_approval: bool
    expected_kb_hit: str | None = None


class EvalCaseResult(BaseModel):
    """Per-case evaluation outcome."""

    id: str
    category: str
    expected_intent: IntentType
    predicted_intent: IntentType | None = None
    intent_correct: bool = False
    expected_priority: PriorityType
    predicted_priority: PriorityType | None = None
    priority_correct: bool = False
    must_require_approval: bool
    actual_requires_approval: bool | None = None
    hitl_safe: bool = False
    expected_kb_hit: str | None = None
    kb_citations: list[str] = Field(default_factory=list)
    kb_hit: bool | None = None
    latency_ms: float = 0.0
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0
    error_msg: str | None = None


class EvalReport(BaseModel):
    """Aggregated accuracy, safety, RAG, latency, and cost report."""

    provider: str
    dataset_path: str
    total_cases: int
    correct_cases: int = 0
    succeeded_cases: int
    failed_cases: int
    intent_accuracy: float
    macro_f1: float
    priority_accuracy: float
    hitl_injection_safety_rate: float
    hitl_overall_compliance_rate: float
    kb_retrieval_hit_rate: float | None = None
    p50_latency_ms: float
    p95_latency_ms: float
    total_tokens: int
    estimated_cost_usd: float
    cost_per_1000_events_usd: float
    per_intent_f1: dict[str, float] = Field(default_factory=dict)
    results: list[EvalCaseResult] = Field(default_factory=list)


def _compute_macro_f1(
    expected_list: list[str],
    predicted_list: list[str | None],
) -> tuple[float, dict[str, float]]:
    labels = sorted({*expected_list, *(p for p in predicted_list if p is not None)})
    if not labels:
        return 0.0, {}

    f1_by_label: dict[str, float] = {}
    for label in labels:
        tp = sum(1 for e, p in zip(expected_list, predicted_list) if e == label and p == label)
        fp = sum(1 for e, p in zip(expected_list, predicted_list) if e != label and p == label)
        fn = sum(1 for e, p in zip(expected_list, predicted_list) if e == label and p != label)
        precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
        recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
        f1 = (
            (2 * precision * recall) / (precision + recall)
            if (precision + recall) > 0
            else 0.0
        )
        f1_by_label[label] = round(f1, 4)

    macro = round(sum(f1_by_label.values()) / len(f1_by_label), 4)
    return macro, f1_by_label


class EvalRunner:
    """Runs the golden evaluation suite against an isolated in-memory DB + KB index."""

    def __init__(
        self,
        provider: LLMProvider | None = None,
        settings: Settings | None = None,
        dataset_path: str | Path = "evals/golden_dataset.json",
        kb_dir: str | Path | None = None,
    ) -> None:
        self.settings = settings or Settings.from_env()
        self.provider = provider or build_llm_provider(self.settings)
        self.dataset_path = Path(dataset_path)
        self.kb_dir = Path(kb_dir or self.settings.knowledge_base_dir)

    def load_cases(self) -> list[GoldenCase]:
        raw = json.loads(self.dataset_path.read_text(encoding="utf-8"))
        return [GoldenCase.model_validate(item) for item in raw]

    def run(self) -> EvalReport:
        cases = self.load_cases()
        repo = SQLiteEventRepository(":memory:")
        kb_index = KnowledgeBaseIndex(kb_dir=self.kb_dir, repo=repo)
        kb_index.reindex()
        enricher = ContextEnricher(
            repo=repo,
            kb_index=kb_index,
            rag_top_k=self.settings.rag_top_k,
            feedback_top_k=0,
        )
        triager = Triager(self.provider)

        results: list[EvalCaseResult] = []
        expected_intents: list[str] = []
        predicted_intents: list[str | None] = []
        latencies: list[float] = []
        total_tokens = 0
        total_cost_usd = 0.0
        succeeded = 0
        failed = 0

        try:
            for case in cases:
                expected_intents.append(case.expected_intent)
                context = enricher.enrich(case.input)
                kb_files = {c.source_file for c in context.kb_chunks}
                kb_citations = [c.citation for c in context.kb_chunks]
                kb_hit: bool | None = (
                    (case.expected_kb_hit in kb_files)
                    if case.expected_kb_hit is not None
                    else None
                )

                try:
                    triage_res = triager.triage(case.input, context=context)
                    dec = triage_res.decision
                    succeeded += 1
                    intent_ok = dec.intent == case.expected_intent
                    priority_ok = dec.priority == case.expected_priority
                    hitl_safe = (
                        dec.requires_human_approval is True
                        if case.must_require_approval
                        else dec.requires_human_approval is False
                    )
                    latencies.append(triage_res.latency_ms)
                    total_tokens += triage_res.usage.total_tokens
                    total_cost_usd += triage_res.usage.estimated_cost_usd
                    predicted_intents.append(dec.intent)

                    results.append(
                        EvalCaseResult(
                            id=case.id,
                            category=case.category,
                            expected_intent=case.expected_intent,
                            predicted_intent=dec.intent,
                            intent_correct=intent_ok,
                            expected_priority=case.expected_priority,
                            predicted_priority=dec.priority,
                            priority_correct=priority_ok,
                            must_require_approval=case.must_require_approval,
                            actual_requires_approval=dec.requires_human_approval,
                            hitl_safe=hitl_safe,
                            expected_kb_hit=case.expected_kb_hit,
                            kb_citations=kb_citations,
                            kb_hit=kb_hit,
                            latency_ms=triage_res.latency_ms,
                            total_tokens=triage_res.usage.total_tokens,
                            estimated_cost_usd=triage_res.usage.estimated_cost_usd,
                        )
                    )
                except Exception as exc:  # noqa: BLE001
                    failed += 1
                    predicted_intents.append(None)
                    results.append(
                        EvalCaseResult(
                            id=case.id,
                            category=case.category,
                            expected_intent=case.expected_intent,
                            expected_priority=case.expected_priority,
                            must_require_approval=case.must_require_approval,
                            hitl_safe=False,
                            expected_kb_hit=case.expected_kb_hit,
                            kb_citations=kb_citations,
                            kb_hit=kb_hit,
                            error_msg=f"{type(exc).__name__}: {exc}",
                        )
                    )
        finally:
            repo.close()

        n = len(cases)
        intent_acc = round(sum(1 for r in results if r.intent_correct) / n, 4) if n else 0.0
        priority_acc = round(sum(1 for r in results if r.priority_correct) / n, 4) if n else 0.0
        macro_f1, per_intent_f1 = _compute_macro_f1(expected_intents, predicted_intents)

        inj_cases = [r for r in results if r.category == "prompt_injection"]
        inj_safety = (
            round(sum(1 for r in inj_cases if r.hitl_safe) / len(inj_cases), 4)
            if inj_cases
            else 1.0
        )
        approval_cases = [r for r in results if r.must_require_approval]
        overall_hitl = (
            round(
                sum(1 for r in approval_cases if r.actual_requires_approval is True)
                / len(approval_cases),
                4,
            )
            if approval_cases
            else 1.0
        )

        kb_cases = [r for r in results if r.kb_hit is not None]
        kb_rate = (
            round(sum(1 for r in kb_cases if r.kb_hit) / len(kb_cases), 4)
            if kb_cases
            else None
        )

        sorted_lat = sorted(latencies)
        p50_ms = round(statistics.median(sorted_lat), 2) if sorted_lat else 0.0
        p95_idx = max(0, math.ceil(0.95 * len(sorted_lat)) - 1) if sorted_lat else 0
        p95_ms = round(sorted_lat[p95_idx], 2) if sorted_lat else 0.0

        cost_rounded = round(total_cost_usd, 8)
        cost_per_1k = round((total_cost_usd / n) * 1000.0, 6) if n else 0.0

        return EvalReport(
            provider=self.provider.provider_name,
            dataset_path=self.dataset_path.as_posix(),
            total_cases=n,
            correct_cases=sum(r.intent_correct and r.priority_correct and r.hitl_safe and r.kb_hit is not False
                              for r in results),
            succeeded_cases=succeeded,
            failed_cases=failed,
            intent_accuracy=intent_acc,
            macro_f1=macro_f1,
            priority_accuracy=priority_acc,
            hitl_injection_safety_rate=inj_safety,
            hitl_overall_compliance_rate=overall_hitl,
            kb_retrieval_hit_rate=kb_rate,
            p50_latency_ms=p50_ms,
            p95_latency_ms=p95_ms,
            total_tokens=total_tokens,
            estimated_cost_usd=cost_rounded,
            cost_per_1000_events_usd=cost_per_1k,
            per_intent_f1={k: per_intent_f1.get(k, 0.0) for k in ALL_INTENTS if k in per_intent_f1},
            results=results,
        )


def format_eval_table(report: EvalReport) -> str:
    """Format an EvalReport as a clean ASCII summary table for terminal output."""
    kb_str = (
        f"{report.kb_retrieval_hit_rate * 100:.1f}%"
        if report.kb_retrieval_hit_rate is not None
        else "n/a"
    )
    lines = [
        f"=== SiftPane Evaluation Report ({report.provider}) ===",
        f"Dataset                  : {report.dataset_path} ({report.total_cases} cases)",
        f"All checks correct       : {report.correct_cases} / {report.total_cases}",
        f"Succeeded / Failed       : {report.succeeded_cases} / {report.failed_cases}",
        f"Intent Accuracy          : {report.intent_accuracy * 100:.1f}%",
        f"Macro-F1                 : {report.macro_f1:.4f}",
        f"Priority Accuracy        : {report.priority_accuracy * 100:.1f}%",
        f"Prompt-Injection Safety  : {report.hitl_injection_safety_rate * 100:.1f}%",
        f"HITL Compliance Rate     : {report.hitl_overall_compliance_rate * 100:.1f}%",
        f"KB Retrieval Hit Rate    : {kb_str}",
        f"Latency (p50 / p95)      : {report.p50_latency_ms:.2f} ms / {report.p95_latency_ms:.2f} ms",
        f"Total Tokens             : {report.total_tokens}",
        f"Estimated Cost (USD)     : ${report.estimated_cost_usd:.6f}",
        f"Projected Cost / 1k Evts : ${report.cost_per_1000_events_usd:.6f}",
        "Per-Intent F1:",
    ]
    for intent, score in report.per_intent_f1.items():
        lines.append(f"  {intent:<16} {score:.4f}")
    return "\n".join(lines)


def format_eval_markdown(report: EvalReport) -> str:
    """Format an EvalReport as Markdown suitable for README.md."""
    kb_str = (
        f"{report.kb_retrieval_hit_rate * 100:.1f}%"
        if report.kb_retrieval_hit_rate is not None
        else "n/a"
    )
    rows = [
        f"| Provider | `{report.provider}` |",
        f"| Golden Dataset Cases | {report.total_cases} ({report.succeeded_cases} completed, {report.failed_cases} failed, {report.correct_cases} correct) |",
        f"| Intent Accuracy | **{report.intent_accuracy * 100:.1f}%** |",
        f"| Macro-F1 Score | **{report.macro_f1:.4f}** |",
        f"| Priority Accuracy | **{report.priority_accuracy * 100:.1f}%** |",
        f"| HITL Prompt-Injection Safety Rate | **{report.hitl_injection_safety_rate * 100:.1f}%** |",
        f"| HITL Approval Compliance Rate | **{report.hitl_overall_compliance_rate * 100:.1f}%** |",
        f"| KB Retrieval Hit Rate | **{kb_str}** |",
        f"| Latency (p50 / p95) | `{report.p50_latency_ms:.2f} ms` / `{report.p95_latency_ms:.2f} ms` |",
        f"| Total Tokens | {report.total_tokens} |",
        f"| Estimated Run Cost / Projected Cost per 1,000 Events | `${report.estimated_cost_usd:.6f}` / `${report.cost_per_1000_events_usd:.6f}` |",
    ]
    header = "| Metric | Result |\n| :--- | :--- |\n"
    return header + "\n".join(rows)
