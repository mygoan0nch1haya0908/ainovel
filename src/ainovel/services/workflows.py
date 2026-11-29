from __future__ import annotations
from ainovel.providers.diagnostics import ResponseFailure, FailureReason, safe_failure_detail, safe_failure_code
from ainovel.services.llm_diagnostics import failure_details, enforce_cooldown

from collections.abc import Mapping, Callable
from copy import deepcopy
from dataclasses import asdict, dataclass, fields, replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import re
from typing import Any, Protocol
from uuid import uuid4

from pydantic import BaseModel
from ainovel.agents.contracts import PlotPointBatchPlanDraft
from ainovel.agents.prompts import PLOT_PLANNER_PROMPT
from ainovel.agents.summary_policy import SUMMARY_OUTPUT_TOKENS
from ainovel.services.stage_planning import PLOT_FORMAT
from sqlalchemy import func, select, update, or_
from sqlalchemy.orm import Session

from ainovel.agents.prompts import (
    AGENT_SCHEMAS,
    V2_AGENT_SCHEMAS,
    V2_BUILTIN_PROMPTS,
)
from ainovel.context import RequiredContextOverflow
from ainovel.models.audit import AuditEvent
from ainovel.models.batch import WritingBatch
from ainovel.models.outline import OutlineVersion
from ainovel.models.project import ConstitutionVersion, NovelProject
from ainovel.models.stage import StoryStage, StageWorkflow, StageRoadmapVersion
from ainovel.models.workflow import (
    GenerationWorkflow,
    ModelAttempt,
    PlanDecision,
    WorkflowArtifact,
    WorkflowStep,
)
from ainovel.providers.contracts import (
    ModelResponse,
    ProviderAuthenticationError,
    ProviderError,
    ProviderProtocolError,
    ProviderTimeout,
    ProviderUnavailable,
)
from ainovel.services.counting import count_visible_characters
from ainovel.services.draft_repair import (
    coverage_is_valid,
    persist_work_draft,
    promote_work_draft,
)
from ainovel.services.prompts import PromptService
from ainovel.services.provider_resolution import validate_profile_binding


@dataclass(frozen=True)
class WorkflowBudgets:
    planner_input: int = 16_000
    planner_output: int = 4_000
    writer_input: int = 32_000
    writer_output: int = 12_000
    summarizer_input: int = 16_000
    summarizer_output: int = SUMMARY_OUTPUT_TOKENS
    reviewer_input: int = 32_000
    reviewer_output: int = 6_000


DEFAULT_BUDGETS = WorkflowBudgets()
PROVIDER_NAMES = frozenset({"fake", "ollama", "openai", "qwen", "compatible"})
WORKFLOW_STATUSES = frozenset(
    {
        "PREPARING",
        "PLANNING",
        "AWAITING_PLAN_APPROVAL",
        "GENERATING_CHAPTERS",
        "REVIEWING_BATCH",
        "CREATING_CANDIDATE_BATCH",
        "AWAITING_CONTENT_APPROVAL",
        "PAUSED_PROVIDER",
        "PAUSED_CONTEXT_OVERFLOW",
        "PAUSED_ATTEMPTS",
        "PAUSED_REVIEW",
        "PAUSED_STALE_VERSION",
        "PAUSED_AUTHOR_CONFIRMATION",
        "COMPLETED",
        "REJECTED",
        "CANCELLED",
        "FAILED",
    }
)
STEP_STATUSES = frozenset({"PENDING", "RUNNING", "COMPLETED", "PAUSED", "FAILED"})
RESUMABLE_WORKFLOW_STATUSES = frozenset(
    {"PAUSED_PROVIDER", "PAUSED_CONTEXT_OVERFLOW", "PAUSED_AUTHOR_CONFIRMATION"}
)

MAX_STEP_ATTEMPTS = 2
EXECUTABLE_WORKFLOW_STATUSES = frozenset(
    {"PLANNING", "GENERATING_CHAPTERS", "REVIEWING_BATCH", "CREATING_CANDIDATE_BATCH"}
)
TERMINAL_WORKFLOW_STATUSES = frozenset(
    {"COMPLETED", "REJECTED", "CANCELLED", "FAILED"}
)

_ALLOWED_WORKFLOW_TRANSITIONS: dict[str, frozenset[str]] = {
    "PREPARING": frozenset({"PLANNING", "CANCELLED", "FAILED"}),
    "PLANNING": frozenset(
        {
            "PLANNING",
            "AWAITING_PLAN_APPROVAL",
            "PAUSED_PROVIDER",
            "PAUSED_CONTEXT_OVERFLOW",
            "PAUSED_ATTEMPTS",
            "PAUSED_STALE_VERSION",
            "CANCELLED",
            "FAILED",
        }
    ),
    "AWAITING_PLAN_APPROVAL": frozenset(
        {"GENERATING_CHAPTERS", "PAUSED_STALE_VERSION", "REJECTED", "CANCELLED", "FAILED"}
    ),
    "GENERATING_CHAPTERS": frozenset(
        {
            "PAUSED_AUTHOR_CONFIRMATION",
            "GENERATING_CHAPTERS",
            "REVIEWING_BATCH",
            "PAUSED_PROVIDER",
            "PAUSED_CONTEXT_OVERFLOW",
            "PAUSED_ATTEMPTS",
            "PAUSED_REVIEW",
            "PAUSED_STALE_VERSION",
            "CANCELLED",
            "FAILED",
        }
    ),
    "REVIEWING_BATCH": frozenset(
        {
            "PAUSED_AUTHOR_CONFIRMATION",
            "REVIEWING_BATCH",
            "CREATING_CANDIDATE_BATCH",
            "PAUSED_PROVIDER",
            "PAUSED_CONTEXT_OVERFLOW",
            "PAUSED_ATTEMPTS",
            "PAUSED_REVIEW",
            "PAUSED_STALE_VERSION",
            "CANCELLED",
            "FAILED",
        }
    ),
    "CREATING_CANDIDATE_BATCH": frozenset(
        {
            "CREATING_CANDIDATE_BATCH",
            "AWAITING_CONTENT_APPROVAL",
            "COMPLETED",
            "REJECTED",
            "PAUSED_STALE_VERSION",
            "CANCELLED",
            "FAILED",
        }
    ),
    "AWAITING_CONTENT_APPROVAL": frozenset(
        {"COMPLETED", "REJECTED", "CANCELLED", "FAILED"}
    ),
    "PAUSED_PROVIDER": frozenset(
        {"PLANNING", "GENERATING_CHAPTERS", "REVIEWING_BATCH", "CANCELLED", "FAILED"}
    ),
    "PAUSED_CONTEXT_OVERFLOW": frozenset(
        {"PLANNING", "GENERATING_CHAPTERS", "REVIEWING_BATCH", "CANCELLED", "FAILED"}
    ),
    "PAUSED_ATTEMPTS": frozenset({"PLANNING", "CANCELLED", "FAILED"}),
    "PAUSED_AUTHOR_CONFIRMATION": frozenset({"GENERATING_CHAPTERS", "REVIEWING_BATCH", "CANCELLED", "FAILED"}),
    "PAUSED_REVIEW": frozenset({"CANCELLED", "FAILED"}),
    "PAUSED_STALE_VERSION": frozenset({"CANCELLED", "FAILED"}),
    "COMPLETED": frozenset(),
    "REJECTED": frozenset(),
    "CANCELLED": frozenset(),
    "FAILED": frozenset(),
}

STEP_RESULT_KINDS = {
    "AUTHOR_EDIT": "author_edit_proposal",
    "EXTRACTING_CHARACTERS": "character_extraction",
    "CORRECTING": "summary_correction_proposal",
    "PLANNING": "batch_plan",
    "WRITING": "chapter_draft",
    "SUMMARIZING": "chapter_summary_delta",
    "REVIEWING": "batch_review",
    "VALIDATING_CHAPTER": "chapter_coverage",
}
STEP_PROMPT_ROLES = {
    "AUTHOR_EDIT": "author_editor",
    "EXTRACTING_CHARACTERS": "character_extractor",
    "CORRECTING": "summary_corrector",
    "PLANNING": "batch_planner",
    "WRITING": "chapter_writer",
    "SUMMARIZING": "chapter_summarizer",
    "REVIEWING": "batch_reviewer",
    "VALIDATING_CHAPTER": "chapter_coverage_reviewer",
}

_SAFE_PROVIDER_FAILURES: tuple[
    tuple[type[ProviderError], str, str, bool], ...
] = (
    (
        ProviderAuthenticationError,
        "provider_authentication",
        "provider authentication failed",
        False,
    ),
    (
        ProviderUnavailable,
        "provider_unavailable",
        "provider is unavailable",
        False,
    ),
    (ProviderTimeout, "provider_timeout", "provider request timed out", True),
    (
        ProviderProtocolError,
        "provider_protocol",
        "provider returned an invalid response",
        True,
    ),
)


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    @staticmethod
    def now() -> datetime:
        return datetime.now(timezone.utc)


class StaleOutlineCompletion(RuntimeError):
    """The provider returned after the workflow's outline snapshot became stale."""


class _AttemptCompletionConflict(RuntimeError):
    pass


@dataclass(frozen=True)
class _ArtifactValues:
    kind: str
    ordinal: int | None
    text_content: str | None
    payload: dict[str, Any]
    visible_char_count: int | None
    content_hash: str


def planning_schema_for_workflow(session, workflow_id: str) -> type[BaseModel]:
    workflow = session.get(GenerationWorkflow, workflow_id)
    if workflow is None:
        raise ValueError('workflow not found')
    mapping = session.get(StageWorkflow, workflow_id)
    if mapping is not None:
        roadmap = session.get(StageRoadmapVersion, mapping.roadmap_id)
        if roadmap.payload.get('format') == PLOT_FORMAT:
            return PlotPointBatchPlanDraft
    return (V2_AGENT_SCHEMAS if workflow.generation_version == 2 else AGENT_SCHEMAS)['batch_planner']


def validate_stage_plan(session, workflow_id: str, payload: dict) -> None:
    from ainovel.services.stages import StageService
    workflow = session.get(GenerationWorkflow, workflow_id)
    plan = planning_schema_for_workflow(session, workflow_id).model_validate(payload)
    if len(plan.chapters) != workflow.requested_chapters:
        raise ValueError('plan chapter count mismatch')
    context = StageService(session).workflow_context(workflow_id)
    if context is None:
        return
    if context.get('format') == PLOT_FORMAT:
        for chapter, slot in zip(plan.chapters, context['slots'], strict=True):
            if (chapter.ordinal, chapter.slot_id, chapter.point_id, chapter.point_ordinal) != (slot['ordinal'], slot['node_id'], slot['point_id'], slot['point_ordinal']):
                raise ValueError('plan chapter slot binding mismatch')
    elif any(chapter.title != node['title'] or chapter.goal != node['goal']
             for chapter, node in zip(plan.chapters, context['nodes'], strict=True)):
        raise ValueError('plan must preserve stage node title and goal')


class WorkflowService:
    def __init__(self, session: Session, clock: Clock | None = None) -> None:
        self.session = session
        self.clock = clock or SystemClock()

    def start(
        self,
        project_id: str,
        provider_name: str,
        model_name: str,
        requested_chapters: int,
        budgets: WorkflowBudgets,
        *,
        generation_version: int = 1,
        automatic_maintenance: bool = False,
        memory_first: bool = False,
        creation_first: bool = False,
        model_profile_version_id: str | None = None,
        _before_commit: Callable[[GenerationWorkflow], None] | None = None,
        _planning_format: str | None = None,
        _in_transaction: bool = False,
    ) -> GenerationWorkflow:
        self._validate_start_arguments(
            provider_name, model_name, requested_chapters, budgets
        )
        if type(generation_version) is not int or generation_version not in {1, 2}:
            raise ValueError("generation version must be 1 or 2")
        if type(automatic_maintenance) is not bool:
            raise ValueError('automatic maintenance must be boolean')
        if type(creation_first) is not bool or (creation_first and generation_version!=2):
            raise ValueError('creation first requires version 2')
        if _planning_format not in {None, PLOT_FORMAT} or (_planning_format and generation_version != 2):
            raise ValueError('invalid planning format')
        try:
            initial_state = self._read_valid_start_state(project_id)
        except Exception:
            self.session.rollback()
            raise
        if not _in_transaction:
            self.session.rollback()
            PromptService(self.session).ensure_builtins()

        try:
            current_state = self._read_valid_start_state(project_id)
        except Exception:
            self.session.rollback()
            raise
        if not _in_transaction:
            self.session.rollback()
        if current_state != initial_state:
            raise ValueError("project state changed before workflow ownership")
        constitution_id, outline_id = current_state
        workflow_id = str(uuid4())

        try:
            ownership = self.session.execute(
                update(NovelProject)
                .where(
                    NovelProject.id == project_id,
                    NovelProject.active_workflow_id.is_(None),
                    NovelProject.active_batch_id.is_(None),
                    NovelProject.current_constitution_version_id == constitution_id,
                    NovelProject.official_outline_version_id == outline_id,
                )
                .values(active_workflow_id=workflow_id)
            )
            if ownership.rowcount != 1:
                self.session.rollback()
                self._raise_start_conflict(project_id)

            profile = validate_profile_binding(
                self.session, provider_name, model_name, model_profile_version_id
            )
            if profile is not None:
                def cap(input_tokens: int, output_tokens: int) -> tuple[int, int]:
                    output = min(output_tokens, profile.output_limit)
                    incoming = min(input_tokens, profile.context_limit - output)
                    if incoming < 1:
                        raise ValueError("model profile context limit is too small")
                    return incoming, output

                planner = cap(budgets.planner_input, budgets.planner_output)
                writer = cap(budgets.writer_input, budgets.writer_output)
                summarizer = cap(budgets.summarizer_input, budgets.summarizer_output)
                reviewer = cap(budgets.reviewer_input, budgets.reviewer_output)
                budgets = replace(
                    budgets, planner_input=planner[0], planner_output=planner[1],
                    writer_input=writer[0], writer_output=writer[1],
                    summarizer_input=summarizer[0], summarizer_output=summarizer[1],
                    reviewer_input=reviewer[0], reviewer_output=reviewer[1],
                )

            workflow = GenerationWorkflow(
                id=workflow_id,
                project_id=project_id,
                base_outline_version_id=outline_id,
                provider_name=provider_name,
                model_name=model_name if profile is not None else model_name.strip(),
                model_profile_version_id=model_profile_version_id,
                requested_chapters=requested_chapters,
                generation_version=generation_version,
                model_call_limit=(
                    4 + 10 * requested_chapters if generation_version == 2 else None
                ),
                total_input_token_limit=(
                    2 * budgets.planner_input
                    + requested_chapters
                    * (
                        6 * budgets.writer_input
                        + 2 * budgets.reviewer_input
                        + 2 * budgets.summarizer_input
                    )
                    + 2 * budgets.reviewer_input
                    if generation_version == 2
                    else None
                ),
                total_output_token_limit=(
                    2 * budgets.planner_output
                    + requested_chapters
                    * (
                        6 * budgets.writer_output
                        + 2 * budgets.reviewer_output
                        + 2 * budgets.summarizer_output
                    )
                    + 2 * budgets.reviewer_output
                    if generation_version == 2
                    else None
                ),
                model_calls_used=0,
                status="PLANNING",
                current_position=0,
                planner_input_tokens=budgets.planner_input,
                planner_output_tokens=budgets.planner_output,
                writer_input_tokens=budgets.writer_input,
                writer_output_tokens=budgets.writer_output,
                summarizer_input_tokens=budgets.summarizer_input,
                summarizer_output_tokens=budgets.summarizer_output,
                reviewer_input_tokens=budgets.reviewer_input,
                reviewer_output_tokens=budgets.reviewer_output,
                actual_input_tokens=0,
                actual_output_tokens=0,
                revision=1,
            )
            self.session.add(workflow)
            self.session.flush()
            prompt_service = PromptService(self.session)
            if generation_version == 1:
                prompt_service.snapshot(
                    workflow.id, AGENT_SCHEMAS, self._prompt_parameters(budgets)
                )
            else:
                prompt_service.snapshot_versioned(
                    workflow.id,
                    {**V2_BUILTIN_PROMPTS, 'batch_planner': PLOT_PLANNER_PROMPT} if _planning_format else V2_BUILTIN_PROMPTS,
                    {**V2_AGENT_SCHEMAS, 'batch_planner': PlotPointBatchPlanDraft} if _planning_format else V2_AGENT_SCHEMAS,
                    self._v2_prompt_parameters(budgets),
                )
            if automatic_maintenance:
                from ainovel.services.writing_maintenance import install_maintenance
                install_maintenance(self.session, workflow.id, 'author')
            self.session.add(
                WorkflowStep(
                    id=str(uuid4()),
                    workflow_id=workflow.id,
                    kind="PLANNING",
                    ordinal=None,
                    position=0,
                    status="PENDING",
                    attempt_count=0,
                    revision=1,
                )
            )
            self._add_audit(
                workflow.project_id,
                workflow.id,
                "workflow_started",
                "author",
                {
                    "provider_name": provider_name,
                    "model_name": model_name if profile is not None else model_name.strip(),
                    "model_profile_version_id": model_profile_version_id,
                    "requested_chapters": requested_chapters,
                    "base_outline_version_id": outline_id,
                    "constitution_id": constitution_id,
                    "next_official_chapter_number": self.session.get(NovelProject, project_id).next_official_chapter_number,
                    "generation_version": generation_version,
                    "budgets": asdict(budgets),
                },
            )
            if _before_commit is not None:
                _before_commit(workflow)
            if memory_first:
                from ainovel.services.memory_first import MemoryFirstService
                MemoryFirstService(self.session).install(workflow)
            if creation_first:
                from ainovel.services.creation_first import install
                install(self.session,workflow.id)
            if _in_transaction:
                self.session.flush()
            else:
                self.session.commit()
            return workflow
        except Exception:
            self.session.rollback()
            raise

    def _start_in_transaction(self, *args, **kwargs) -> GenerationWorkflow:
        return self.start(*args, **kwargs, _in_transaction=True)

    def claim_step(
        self,
        workflow_id: str,
        expected_statuses: set[str] | frozenset[str],
        worker_id: str,
        lease_seconds: int = 300,
        *, writer_lease_seconds: int | None = None,
        coverage_lease_seconds: int | None = None,
        summary_lease_seconds: int | None = None,
        correction_lease_seconds: int = 720,
    ) -> WorkflowStep | None:
        statuses = frozenset(expected_statuses)
        if not statuses or not statuses <= WORKFLOW_STATUSES:
            raise ValueError("expected workflow statuses are invalid")
        normalized_worker = worker_id.strip() if isinstance(worker_id, str) else ""
        if not normalized_worker:
            raise ValueError("worker id is required")
        if type(lease_seconds) is not int or lease_seconds <= 0:
            raise ValueError("lease seconds must be a positive integer")
        if writer_lease_seconds is not None and (type(writer_lease_seconds) is not int or writer_lease_seconds <= 0):
            raise ValueError('writer lease seconds must be a positive integer')
        if coverage_lease_seconds is not None and (type(coverage_lease_seconds) is not int or coverage_lease_seconds <= 0):
            raise ValueError('coverage lease seconds must be a positive integer')
        if summary_lease_seconds is not None and (type(summary_lease_seconds) is not int or summary_lease_seconds <= 0):
            raise ValueError('summary lease seconds must be a positive integer')
        from ainovel.agents.correction_policy import CORRECTION_LEASE_SECONDS
        if type(correction_lease_seconds) is not int or correction_lease_seconds < CORRECTION_LEASE_SECONDS:
            raise ValueError('correction lease must be at least 720 seconds')
        now = self._aware_utc(self.clock.now())
        lease_expires_at = now + timedelta(seconds=lease_seconds)

        self.session.expire_all()
        workflow = self.session.get(GenerationWorkflow, workflow_id)
        if workflow is None:
            self.session.rollback()
            raise ValueError("workflow not found")
        if workflow.status not in statuses:
            self.session.rollback()
            return None
        project = self.session.get(NovelProject, workflow.project_id)
        if project is None or project.active_workflow_id != workflow.id:
            self.session.rollback()
            return None
        step = self.session.scalar(
            select(WorkflowStep).where(
                WorkflowStep.workflow_id == workflow.id,
                WorkflowStep.position == workflow.current_position,
            )
        )
        if not self._inputs_are_current(workflow, project):
            if step is not None and step.status in {"PENDING", "RUNNING"}:
                self._pause_stale_workflow(workflow, step)
            else:
                self.session.rollback()
            return None
        from ainovel.services.partial_approval import active_segment, has_segments
        segment = active_segment(self.session, workflow.id)
        from ainovel.services.character_backfill import backfill_item
        extraction = backfill_item(self.session,step.id) if step and step.kind=='EXTRACTING_CHARACTERS' else None
        if segment and not extraction and (step is None or step.kind != 'AUTHOR_EDIT') and (step is None or step.id not in (
                segment.artifact_manifest.get('review_step_id'), segment.artifact_manifest.get('candidate_step_id'),
                segment.artifact_manifest.get('correction_step_id'))):
            self.session.rollback()
            return None
        if (step is not None and step.kind == 'REVIEWING' and step.ordinal is None
                and has_segments(self.session, workflow.id) and not segment):
            workflow.status = 'PAUSED_AUTHOR_CONFIRMATION'
            workflow.revision += 1
            step.status = 'PAUSED'
            step.revision += 1
            self.session.commit()
            return None
        if (
            step is None
            or step.status != "PENDING"
            or step.active_artifact_id is not None
            or step.lease_owner is not None
            or step.lease_expires_at is not None
        ):
            self.session.rollback()
            return None

        self._require_transition(workflow.status, workflow.status)
        if step.kind == 'WRITING' and writer_lease_seconds is not None:
            lease_expires_at = now + timedelta(seconds=writer_lease_seconds)
        if step.kind == 'VALIDATING_CHAPTER' and coverage_lease_seconds is not None:
            lease_expires_at = now + timedelta(seconds=coverage_lease_seconds)
        if step.kind == 'SUMMARIZING' and summary_lease_seconds is not None:
            lease_expires_at = now + timedelta(seconds=summary_lease_seconds)
        if step.kind in {'CORRECTING','EXTRACTING_CHARACTERS','AUTHOR_EDIT'}:
            lease_expires_at = now + timedelta(seconds=correction_lease_seconds)
        workflow_claim = self.session.execute(
            update(GenerationWorkflow)
            .where(
                GenerationWorkflow.id == workflow.id,
                GenerationWorkflow.status == workflow.status,
                GenerationWorkflow.revision == workflow.revision,
                GenerationWorkflow.current_position == workflow.current_position,
            )
            .values(revision=workflow.revision + 1)
        )
        if workflow_claim.rowcount != 1:
            self.session.rollback()
            return None
        step_claim = self.session.execute(
            update(WorkflowStep)
            .where(
                WorkflowStep.id == step.id,
                WorkflowStep.workflow_id == workflow.id,
                WorkflowStep.status == "PENDING",
                WorkflowStep.revision == step.revision,
                WorkflowStep.active_artifact_id.is_(None),
                WorkflowStep.lease_owner.is_(None),
                WorkflowStep.lease_expires_at.is_(None),
            )
            .values(
                status="RUNNING",
                lease_owner=normalized_worker,
                lease_expires_at=lease_expires_at,
                revision=step.revision + 1,
            )
        )
        if step_claim.rowcount != 1:
            self.session.rollback()
            return None
        try:
            self.session.commit()
        except Exception:
            self.session.rollback()
            raise
        return step

    def recover_expired_claims(self, workflow_id: str, now: datetime) -> int:
        normalized_now = self._aware_utc(now)
        self.session.expire_all()
        workflow = self.session.get(GenerationWorkflow, workflow_id)
        if workflow is None:
            self.session.rollback()
            raise ValueError("workflow not found")
        candidates = self.session.scalars(
            select(WorkflowStep)
            .where(
                WorkflowStep.workflow_id == workflow.id,
                WorkflowStep.status == "RUNNING",
                WorkflowStep.active_artifact_id.is_(None),
                WorkflowStep.lease_owner.is_not(None),
                WorkflowStep.lease_expires_at.is_not(None),
                WorkflowStep.lease_expires_at <= normalized_now,
            )
            .order_by(WorkflowStep.position)
        ).all()
        if not candidates:
            self.session.rollback()
            return 0

        self._require_transition(workflow.status, workflow.status)
        workflow_claim = self.session.execute(
            update(GenerationWorkflow)
            .where(
                GenerationWorkflow.id == workflow.id,
                GenerationWorkflow.status == workflow.status,
                GenerationWorkflow.revision == workflow.revision,
            )
            .values(revision=workflow.revision + 1)
        )
        if workflow_claim.rowcount != 1:
            self.session.rollback()
            return 0

        recovered_ids: list[str] = []
        for step in candidates:
            abandoned_attempt = self.session.scalar(
                select(ModelAttempt.id)
                .where(
                    ModelAttempt.step_id == step.id,
                    ModelAttempt.status == "RUNNING",
                )
                .limit(1)
            )
            protocol_failure_count = step.protocol_failure_count
            if (
                workflow.generation_version == 2
                and step.kind == "WRITING"
                and abandoned_attempt is not None
            ):
                protocol_failure_count += 1
            recovered = self.session.execute(
                update(WorkflowStep)
                .where(
                    WorkflowStep.id == step.id,
                    WorkflowStep.workflow_id == workflow.id,
                    WorkflowStep.status == "RUNNING",
                    WorkflowStep.revision == step.revision,
                    WorkflowStep.active_artifact_id.is_(None),
                    WorkflowStep.lease_owner == step.lease_owner,
                    WorkflowStep.lease_expires_at == step.lease_expires_at,
                    WorkflowStep.lease_expires_at <= normalized_now,
                )
                .values(
                    status="PENDING",
                    lease_owner=None,
                    lease_expires_at=None,
                    protocol_failure_count=protocol_failure_count,
                    revision=step.revision + 1,
                )
            )
            if recovered.rowcount == 1:
                recovered_ids.append(step.id)
        if not recovered_ids:
            self.session.rollback()
            return 0
        self.session.execute(
            update(ModelAttempt)
            .where(
                ModelAttempt.step_id.in_(recovered_ids),
                ModelAttempt.status == "RUNNING",
            )
            .values(
                status="FAILED",
                error_code="lease_expired",
                error_detail="step lease expired before completion",
            )
        )
        try:
            self.session.commit()
        except Exception:
            self.session.rollback()
            raise
        return len(recovered_ids)

    def record_attempt_start(
        self, step_id: str, request_digest: str, *, claim_revision: int, request=None, capabilities=None
    ) -> ModelAttempt:
        if (
            not isinstance(request_digest, str)
            or re.fullmatch(r"[0-9a-f]{64}", request_digest) is None
        ):
            raise ValueError("request digest must be a canonical SHA-256 hex digest")
        normalized_digest = request_digest
        now = self._aware_utc(self.clock.now())
        self.session.expire_all()
        step = self.session.get(WorkflowStep, step_id)
        if step is None:
            self.session.rollback()
            raise ValueError("workflow step not found")
        workflow = self.session.get(GenerationWorkflow, step.workflow_id)
        if workflow is None:
            self.session.rollback()
            raise ValueError("workflow not found")
        if (
            step.status != "RUNNING"
            or step.revision != claim_revision
            or step.lease_owner is None
            or step.lease_expires_at is None
            or step.lease_expires_at <= now
        ):
            self.session.rollback()
            raise ValueError("attempt start requires an active step lease")
        attempt_limit_count = (
            step.protocol_failure_count
            if workflow.generation_version == 2 and step.kind == "WRITING"
            else step.attempt_count
        )
        from ainovel.services.chapter_retry import has_retry_grant
        if attempt_limit_count >= MAX_STEP_ATTEMPTS and not has_retry_grant(self.session, step, step.attempt_count + 1):
            self._pause_attempt_exhaustion(workflow, step)
            raise ValueError("maximum step attempts reached")
        if workflow.generation_version == 2:
            input_budget, output_budget = self._step_token_budget(workflow, step, capabilities=capabilities)
            if request is not None and (request.max_input_tokens > input_budget or request.max_output_tokens > output_budget):
                self._pause_workflow_budget_exhaustion(workflow, step)
                raise ValueError('request exceeds reserved step budget')
            if (
                workflow.model_call_limit is None
                or workflow.total_input_token_limit is None
                or workflow.total_output_token_limit is None
                or workflow.model_calls_used >= workflow.model_call_limit
                or workflow.actual_input_tokens + input_budget
                > workflow.total_input_token_limit
                or workflow.actual_output_tokens + output_budget
                > workflow.total_output_token_limit
            ):
                self._pause_workflow_budget_exhaustion(workflow, step)
                raise ValueError("workflow model budget exhausted")

        attempt_number = step.attempt_count + 1
        self._require_transition(workflow.status, workflow.status)
        workflow_claim = self.session.execute(
            update(GenerationWorkflow)
            .where(
                GenerationWorkflow.id == workflow.id,
                GenerationWorkflow.status == workflow.status,
                GenerationWorkflow.revision == workflow.revision,
                GenerationWorkflow.current_position == step.position,
            )
            .values(
                revision=workflow.revision + 1,
                model_calls_used=(
                    workflow.model_calls_used + 1
                    if workflow.generation_version == 2
                    else workflow.model_calls_used
                ),
            )
        )
        step_claim = self.session.execute(
            update(WorkflowStep)
            .where(
                WorkflowStep.id == step.id,
                WorkflowStep.workflow_id == workflow.id,
                WorkflowStep.status == "RUNNING",
                WorkflowStep.revision == step.revision,
                WorkflowStep.attempt_count == step.attempt_count,
                WorkflowStep.lease_owner == step.lease_owner,
                WorkflowStep.lease_expires_at == step.lease_expires_at,
                WorkflowStep.revision == claim_revision,
                WorkflowStep.lease_expires_at > now,
                ~select(ModelAttempt.id).where(
                    ModelAttempt.step_id == step.id,
                    ModelAttempt.status == "RUNNING",
                ).exists(),
            )
            .values(
                attempt_count=attempt_number,
                revision=step.revision + 1,
            )
        )
        if workflow_claim.rowcount != 1 or step_claim.rowcount != 1:
            self.session.rollback()
            raise ValueError("attempt start conflict")
        attempt = ModelAttempt(
            id=str(uuid4()),
            step_id=step.id,
            attempt_number=attempt_number,
            status="RUNNING",
            request_digest=normalized_digest,
        )
        self.session.add(attempt)
        if request is not None:
            from ainovel.context.budget import ConservativeEstimator
            self.session.add(AuditEvent(id=str(uuid4()), project_id=workflow.project_id,
                entity_type='model_attempt', entity_id=attempt.id, action='model_output_capacity', actor='system',
                details={'limit':request.max_output_tokens,
                         'ceiling':self._configured_step_token_budget(workflow, step)[1],
                         'input_capacity':request.max_input_tokens,
                         'estimated_input_tokens':ConservativeEstimator().estimate(json.dumps(asdict(request),ensure_ascii=False)),
                         'truncated':False}))
        try:
            self.session.commit()
        except Exception:
            self.session.rollback()
            raise
        return attempt

    def preflight_model_budget(
        self, step_id: str, worker_id: str, *, claim_revision: int, capabilities=None
    ) -> bool:
        self.session.expire_all()
        step = self.session.get(WorkflowStep, step_id)
        workflow = (
            self.session.get(GenerationWorkflow, step.workflow_id)
            if step is not None
            else None
        )
        if (
            step is None
            or workflow is None
            or step.status != "RUNNING"
            or step.revision != claim_revision
            or step.lease_owner != worker_id
        ):
            self.session.rollback()
            raise ValueError("budget preflight requires the active step lease")
        if workflow.generation_version != 2:
            self.session.rollback()
            return True
        input_budget, output_budget = self._step_token_budget(workflow, step, capabilities=capabilities)
        available = (
            workflow.model_call_limit is not None
            and workflow.total_input_token_limit is not None
            and workflow.total_output_token_limit is not None
            and workflow.model_calls_used < workflow.model_call_limit
            and workflow.actual_input_tokens + input_budget
            <= workflow.total_input_token_limit
            and workflow.actual_output_tokens + output_budget
            <= workflow.total_output_token_limit
        )
        if available:
            self.session.rollback()
            return True
        self._pause_workflow_budget_exhaustion(workflow, step)
        return False

    def pause_context_overflow(
        self,
        step_id: str,
        worker_id: str,
        error: RequiredContextOverflow,
        *,
        claim_revision: int,
    ) -> GenerationWorkflow:
        normalized_worker = worker_id.strip() if isinstance(worker_id, str) else ""
        if not normalized_worker:
            raise ValueError("worker id is required")
        if not isinstance(error, RequiredContextOverflow):
            raise TypeError("context overflow pause requires RequiredContextOverflow")
        now = self._aware_utc(self.clock.now())
        self.session.expire_all()
        step = self.session.get(WorkflowStep, step_id)
        workflow = (
            self.session.get(GenerationWorkflow, step.workflow_id)
            if step is not None
            else None
        )
        running_attempt_id = (
            self.session.scalar(
                select(ModelAttempt.id)
                .where(
                    ModelAttempt.step_id == step.id,
                    ModelAttempt.status == "RUNNING",
                )
                .limit(1)
            )
            if step is not None
            else None
        )
        if (
            step is None
            or workflow is None
            or workflow.status not in EXECUTABLE_WORKFLOW_STATUSES
            or workflow.current_position != step.position
            or step.kind not in STEP_PROMPT_ROLES
            or step.status != "RUNNING"
            or step.revision != claim_revision
            or step.active_artifact_id is not None
            or step.lease_owner != normalized_worker
            or step.lease_expires_at is None
            or step.lease_expires_at <= now
            or running_attempt_id is not None
        ):
            self.session.rollback()
            raise ValueError("context overflow pause conflict")

        self._require_transition(workflow.status, "PAUSED_CONTEXT_OVERFLOW")
        try:
            workflow_claim = self.session.execute(
                update(GenerationWorkflow)
                .where(
                    GenerationWorkflow.id == workflow.id,
                    GenerationWorkflow.status == workflow.status,
                    GenerationWorkflow.revision == workflow.revision,
                    GenerationWorkflow.current_position == step.position,
                )
                .values(
                    status="PAUSED_CONTEXT_OVERFLOW",
                    revision=workflow.revision + 1,
                    last_error_code=("memory_sources_unavailable" if error.stable_key == "memory_sources_unavailable" else "required_context_overflow"),
                    last_error_detail=(
                        "记忆来源缺失或已失效，请查看输入预览；没有发送模型请求。" if error.stable_key == "memory_sources_unavailable"
                        else "required context exceeds the available input budget"
                    ),
                )
            )
            step_claim = self.session.execute(
                update(WorkflowStep)
                .where(
                    WorkflowStep.id == step.id,
                    WorkflowStep.workflow_id == workflow.id,
                    WorkflowStep.status == "RUNNING",
                    WorkflowStep.revision == step.revision,
                    WorkflowStep.attempt_count == step.attempt_count,
                    WorkflowStep.active_artifact_id.is_(None),
                    WorkflowStep.lease_owner == normalized_worker,
                    WorkflowStep.lease_expires_at == step.lease_expires_at,
                    WorkflowStep.revision == claim_revision,
                    WorkflowStep.lease_expires_at > now,
                    ~select(ModelAttempt.id)
                    .where(
                        ModelAttempt.step_id == step.id,
                        ModelAttempt.status == "RUNNING",
                    )
                    .exists(),
                )
                .values(
                    status="PAUSED",
                    lease_owner=None,
                    lease_expires_at=None,
                    revision=step.revision + 1,
                )
            )
            if workflow_claim.rowcount != 1 or step_claim.rowcount != 1:
                raise ValueError("context overflow pause conflict")
            self._add_audit(
                workflow.project_id,
                workflow.id,
                "workflow_paused",
                "system",
                {"reason": "required_context_overflow"},
            )
            self.session.commit()
            return workflow
        except Exception:
            self.session.rollback()
            raise

    def pause_provider_failure(
        self,
        step_id: str,
        worker_id: str,
        error: ProviderError,
        *,
        claim_revision: int,
    ) -> GenerationWorkflow:
        normalized_worker = worker_id.strip() if isinstance(worker_id, str) else ""
        if not normalized_worker:
            raise ValueError("worker id is required")
        if not isinstance(error, ProviderError):
            raise TypeError("provider pause requires a typed ProviderError")
        code, detail, _retryable = self._provider_failure(error)
        now = self._aware_utc(self.clock.now())
        self.session.expire_all()
        step = self.session.get(WorkflowStep, step_id)
        workflow = (
            self.session.get(GenerationWorkflow, step.workflow_id)
            if step is not None
            else None
        )
        running_attempt_id = (
            self.session.scalar(
                select(ModelAttempt.id)
                .where(
                    ModelAttempt.step_id == step.id,
                    ModelAttempt.status == "RUNNING",
                )
                .limit(1)
            )
            if step is not None
            else None
        )
        if (
            step is None
            or workflow is None
            or workflow.status not in EXECUTABLE_WORKFLOW_STATUSES
            or workflow.current_position != step.position
            or step.kind not in STEP_PROMPT_ROLES
            or step.status != "RUNNING"
            or step.revision != claim_revision
            or step.active_artifact_id is not None
            or step.lease_owner != normalized_worker
            or step.lease_expires_at is None
            or step.lease_expires_at <= now
            or running_attempt_id is not None
        ):
            self.session.rollback()
            raise ValueError("provider pause conflict")

        self._require_transition(workflow.status, "PAUSED_PROVIDER")
        try:
            workflow_claim = self.session.execute(
                update(GenerationWorkflow)
                .where(
                    GenerationWorkflow.id == workflow.id,
                    GenerationWorkflow.status == workflow.status,
                    GenerationWorkflow.revision == workflow.revision,
                    GenerationWorkflow.current_position == step.position,
                )
                .values(
                    status="PAUSED_PROVIDER",
                    revision=workflow.revision + 1,
                    last_error_code=code,
                    last_error_detail=detail,
                )
            )
            step_claim = self.session.execute(
                update(WorkflowStep)
                .where(
                    WorkflowStep.id == step.id,
                    WorkflowStep.workflow_id == workflow.id,
                    WorkflowStep.status == "RUNNING",
                    WorkflowStep.revision == step.revision,
                    WorkflowStep.attempt_count == step.attempt_count,
                    WorkflowStep.active_artifact_id.is_(None),
                    WorkflowStep.lease_owner == normalized_worker,
                    WorkflowStep.lease_expires_at == step.lease_expires_at,
                    WorkflowStep.revision == claim_revision,
                    WorkflowStep.lease_expires_at > now,
                    ~select(ModelAttempt.id)
                    .where(
                        ModelAttempt.step_id == step.id,
                        ModelAttempt.status == "RUNNING",
                    )
                    .exists(),
                )
                .values(
                    status="PAUSED",
                    lease_owner=None,
                    lease_expires_at=None,
                    revision=step.revision + 1,
                )
            )
            if workflow_claim.rowcount != 1 or step_claim.rowcount != 1:
                raise ValueError("provider pause conflict")
            self._add_audit(
                workflow.project_id,
                workflow.id,
                "workflow_paused",
                "system",
                {"reason": code},
            )
            self.session.commit()
            return workflow
        except Exception:
            self.session.rollback()
            raise

    def complete_attempt(
        self,
        attempt_id: str,
        response: ModelResponse,
        artifact: BaseModel | Mapping[str, object],
        finalize_step: bool = True,
    ) -> WorkflowArtifact | None:
        self._validate_response(response)
        self.session.expire_all()
        attempt = self.session.get(ModelAttempt, attempt_id)
        if attempt is None:
            self.session.rollback()
            raise ValueError("model attempt not found")
        step = self.session.get(WorkflowStep, attempt.step_id)
        workflow = (
            self.session.get(GenerationWorkflow, step.workflow_id)
            if step is not None
            else None
        )
        project = (
            self.session.get(NovelProject, workflow.project_id)
            if workflow is not None
            else None
        )
        now = self._aware_utc(self.clock.now())
        if (
            step is None
            or workflow is None
            or project is None
            or project.active_workflow_id != workflow.id
            or attempt.status != "RUNNING"
            or attempt.attempt_number != step.attempt_count
            or step.status != "RUNNING"
            or step.active_artifact_id is not None
            or step.lease_owner is None
            or step.lease_expires_at is None
            or step.lease_expires_at <= now
            or workflow.current_position != step.position
        ):
            self.session.rollback()
            if step is not None and step.kind == 'EXTRACTING_CHARACTERS':
                from ainovel.services.character_backfill import CharacterBackfillService
                if CharacterBackfillService(self.session).reject_unowned_response(attempt_id,response):
                    raise StaleOutlineCompletion('project ownership changed during character extraction')
            raise ValueError("attempt completion conflict")
        if not finalize_step and not (
            step.kind == "REVIEWING"
            or workflow.generation_version == 2 and step.kind == "WRITING"
        ):
            self.session.rollback()
            raise ValueError("workflow step may not persist a non-final artifact")
        if not self._inputs_are_current(workflow, project):
            self.session.rollback()
            if self._pause_stale_attempt_completion(attempt_id, response):
                raise StaleOutlineCompletion(
                    "official outline changed during provider call"
                )
            raise ValueError("attempt completion conflict")

        over_budget = workflow.generation_version == 2 and (
            workflow.total_input_token_limit is None
            or workflow.total_output_token_limit is None
            or workflow.actual_input_tokens + (response.input_tokens or 0)
            > workflow.total_input_token_limit
            or workflow.actual_output_tokens + (response.output_tokens or 0)
            > workflow.total_output_token_limit
        )
        try:
            artifact_values = self._artifact_values(workflow, step, artifact, apply_local_edits=not over_budget)
            effective_finalize = finalize_step
            if not finalize_step and step.kind == "REVIEWING":
                evidence_requested = (
                    artifact_values.payload.get("passed") is False
                    and bool(artifact_values.payload.get("evidence_queries"))
                )
                if not evidence_requested:
                    raise ValueError("reviewer evidence request is invalid")
                if attempt.attempt_number != 1:
                    effective_finalize = True
            target_status, target_position, target_step_status, make_active = (
                self._completion_transition(
                    workflow, step, artifact_values, effective_finalize
                )
            )
            if over_budget:
                target_status, target_position, target_step_status, make_active = (
                    "PAUSED_ATTEMPTS", step.position, "PAUSED", False
                )
            from ainovel.services.chapter_retry import has_retry_grant, continuation_requested
            stop_after_retry = (
                not over_budget and target_status != 'PAUSED_REVIEW' and step.kind != 'PLANNING'
                and has_retry_grant(self.session, step, attempt.attempt_number, include_correction=False)
                and not continuation_requested(self.session, workflow.id)
            )
            if stop_after_retry:
                target_status = 'PAUSED_AUTHOR_CONFIRMATION'
                if target_position == step.position:
                    target_step_status = 'PAUSED'
            self._require_transition(workflow.status, target_status)
        except Exception:
            self.session.rollback()
            raise
        artifact_row = None if over_budget else WorkflowArtifact(
            id=str(uuid4()),
            workflow_id=workflow.id,
            step_id=step.id,
            kind=artifact_values.kind,
            ordinal=artifact_values.ordinal,
            text_content=artifact_values.text_content,
            payload=deepcopy(artifact_values.payload),
            visible_char_count=artifact_values.visible_char_count,
            content_hash=artifact_values.content_hash,
        )
        if artifact_row is not None:
            self.session.add(artifact_row)
        try:
            if artifact_row is not None and step.kind == 'PLANNING' and planning_schema_for_workflow(self.session, workflow.id) is PlotPointBatchPlanDraft:
                from ainovel.agents.plan_bindings import restored_fields
                fields = restored_fields(response.structured, artifact_values.payload)
                if fields:
                    self._add_audit(workflow.project_id, workflow.id, 'plan_bindings_adapted', 'system',
                                    {'attempt_id': attempt.id, 'artifact_id': artifact_row.id,
                                     'source': 'reserved_stage_slots', 'fields': fields})
            self.session.flush()
            promoted_artifact = None
            if stop_after_retry and target_position != step.position:
                held = self.session.execute(update(WorkflowStep).where(
                    WorkflowStep.workflow_id == workflow.id, WorkflowStep.position == target_position,
                    WorkflowStep.status == 'PENDING', WorkflowStep.lease_owner.is_(None)).values(
                        status='PAUSED', revision=WorkflowStep.revision+1))
                if held.rowcount != 1:
                    raise ValueError('next step changed during manual retry completion')
            if artifact_row is not None and workflow.generation_version == 2 and step.kind == "WRITING":
                persist_work_draft(
                    self.session, workflow, step, attempt, artifact_row
                )
            if (
                artifact_row is not None
                and workflow.generation_version == 2
                and step.kind == "VALIDATING_CHAPTER"
                and target_status != "PAUSED_REVIEW"
            ):
                promoted_artifact = promote_work_draft(
                    self.session, workflow, step
                )
                self.session.add(promoted_artifact)
                self.session.flush()
            workflow_claim = self.session.execute(
                update(GenerationWorkflow)
                .where(
                    GenerationWorkflow.id == workflow.id,
                    GenerationWorkflow.status == workflow.status,
                    GenerationWorkflow.revision == workflow.revision,
                    GenerationWorkflow.current_position == step.position,
                    self._stage_current_predicate(workflow.id),
                    select(NovelProject.id)
                    .where(
                        NovelProject.id == workflow.project_id,
                        NovelProject.active_workflow_id == workflow.id,
                        NovelProject.official_outline_version_id
                        == workflow.base_outline_version_id,
                    )
                    .exists(),
                )
                .values(
                    status=target_status,
                    current_position=target_position,
                    actual_input_tokens=GenerationWorkflow.actual_input_tokens
                    + (response.input_tokens or 0),
                    actual_output_tokens=GenerationWorkflow.actual_output_tokens
                    + (response.output_tokens or 0),
                    revision=workflow.revision + 1,
                    last_error_code=(
                        "workflow_budget_exhausted" if over_budget
                        else "review_blocked" if target_status == "PAUSED_REVIEW" else None
                    ),
                    last_error_detail=(
                        "workflow model call or token budget exhausted" if over_budget
                        else ("chapter coverage requires author attention"
                              if step.kind == "VALIDATING_CHAPTER"
                              else "batch review requires author attention")
                        if target_status == "PAUSED_REVIEW" else None
                    ),
                )
            )
            step_claim = self.session.execute(
                update(WorkflowStep)
                .where(
                    WorkflowStep.id == step.id,
                    WorkflowStep.workflow_id == workflow.id,
                    WorkflowStep.status == "RUNNING",
                    WorkflowStep.revision == step.revision,
                    WorkflowStep.attempt_count == attempt.attempt_number,
                    WorkflowStep.active_artifact_id.is_(None),
                    WorkflowStep.lease_owner == step.lease_owner,
                    WorkflowStep.lease_expires_at == step.lease_expires_at,
                )
                .values(
                    status=target_step_status,
                    active_artifact_id=(
                        (promoted_artifact or artifact_row).id
                        if make_active
                        else None
                    ),
                    protocol_failure_count=(
                        0
                        if workflow.generation_version == 2
                        and step.kind == "WRITING"
                        else step.protocol_failure_count
                    ),
                    lease_owner=None,
                    lease_expires_at=None,
                    revision=step.revision + 1,
                )
            )
            attempt_claim = self.session.execute(
                update(ModelAttempt)
                .where(
                    ModelAttempt.id == attempt.id,
                    ModelAttempt.step_id == step.id,
                    ModelAttempt.attempt_number == step.attempt_count,
                    ModelAttempt.status == "RUNNING",
                )
                .values(
                    status="FAILED" if over_budget else "COMPLETED",
                    provider_response_id=response.provider_response_id,
                    input_tokens=response.input_tokens,
                    output_tokens=response.output_tokens,
                    latency_ms=response.latency_ms,
                    error_code="workflow_budget_exhausted" if over_budget else None,
                    error_detail="workflow token budget exceeded by response" if over_budget else None,
                )
            )
            if (
                workflow_claim.rowcount != 1
                or step_claim.rowcount != 1
                or attempt_claim.rowcount != 1
            ):
                raise _AttemptCompletionConflict
            if artifact_row is not None and step.kind=='SUMMARIZING' and 'character_observations' in artifact_row.payload:
                self.session.expire_all()
                from ainovel.services.character_memory import CharacterMemoryService, CharacterEvidenceError
                try:
                    CharacterMemoryService(self.session).register(artifact_row.id)
                except ValueError as error:
                    raise CharacterEvidenceError('character observation evidence rejected') from error
            if artifact_row is not None and step.kind=='EXTRACTING_CHARACTERS':
                self.session.expire_all()
                from ainovel.services.character_backfill import CharacterBackfillService
                from ainovel.services.character_memory import CharacterEvidenceError
                try:
                    backfill=CharacterBackfillService(self.session)
                    backfill.register(step.id,artifact_row.id)
                    backfill.complete_in_transaction(step.id,artifact_row.id)
                except ValueError as error:
                    raise CharacterEvidenceError('character extraction evidence rejected') from error
            self.session.commit()
            return artifact_row
        except _AttemptCompletionConflict:
            self.session.rollback()
            if self._pause_stale_attempt_completion(attempt_id, response):
                raise StaleOutlineCompletion(
                    "official outline changed during attempt completion"
                )
            raise ValueError("attempt completion conflict") from None
        except Exception:
            self.session.rollback()
            raise

    def _pause_stale_attempt_completion(
        self, attempt_id: str, response: ModelResponse
    ) -> bool:
        self.session.expire_all()
        attempt = self.session.get(ModelAttempt, attempt_id)
        step = (
            self.session.get(WorkflowStep, attempt.step_id)
            if attempt is not None
            else None
        )
        workflow = (
            self.session.get(GenerationWorkflow, step.workflow_id)
            if step is not None
            else None
        )
        project = (
            self.session.get(NovelProject, workflow.project_id)
            if workflow is not None
            else None
        )
        now = self._aware_utc(self.clock.now())
        if (
            attempt is None
            or step is None
            or workflow is None
            or project is None
            or project.active_workflow_id != workflow.id
            or self._inputs_are_current(workflow, project)
            or attempt.status != "RUNNING"
            or attempt.attempt_number != step.attempt_count
            or step.status != "RUNNING"
            or step.active_artifact_id is not None
            or step.lease_owner is None
            or step.lease_expires_at is None
            or step.lease_expires_at <= now
            or workflow.current_position != step.position
        ):
            self.session.rollback()
            return False
        self._require_transition(workflow.status, "PAUSED_STALE_VERSION")
        try:
            stale_project = (
                select(NovelProject.id)
                .where(
                    NovelProject.id == workflow.project_id,
                    NovelProject.active_workflow_id == workflow.id,
                    or_(NovelProject.official_outline_version_id != workflow.base_outline_version_id,
                        ~self._stage_current_predicate(workflow.id)),
                )
                .exists()
            )
            workflow_claim = self.session.execute(
                update(GenerationWorkflow)
                .where(
                    GenerationWorkflow.id == workflow.id,
                    GenerationWorkflow.status == workflow.status,
                    GenerationWorkflow.revision == workflow.revision,
                    GenerationWorkflow.current_position == step.position,
                    stale_project,
                )
                .values(
                    status="PAUSED_STALE_VERSION",
                    actual_input_tokens=GenerationWorkflow.actual_input_tokens
                    + (response.input_tokens or 0),
                    actual_output_tokens=GenerationWorkflow.actual_output_tokens
                    + (response.output_tokens or 0),
                    revision=workflow.revision + 1,
                    last_error_code="stale_outline",
                    last_error_detail=(
                        "the official outline changed during the provider call"
                    ),
                )
            )
            step_claim = self.session.execute(
                update(WorkflowStep)
                .where(
                    WorkflowStep.id == step.id,
                    WorkflowStep.workflow_id == workflow.id,
                    WorkflowStep.status == "RUNNING",
                    WorkflowStep.revision == step.revision,
                    WorkflowStep.attempt_count == attempt.attempt_number,
                    WorkflowStep.active_artifact_id.is_(None),
                    WorkflowStep.lease_owner == step.lease_owner,
                    WorkflowStep.lease_expires_at == step.lease_expires_at,
                    WorkflowStep.lease_expires_at > now,
                )
                .values(
                    status="PAUSED",
                    lease_owner=None,
                    lease_expires_at=None,
                    revision=step.revision + 1,
                )
            )
            attempt_claim = self.session.execute(
                update(ModelAttempt)
                .where(
                    ModelAttempt.id == attempt.id,
                    ModelAttempt.step_id == step.id,
                    ModelAttempt.attempt_number == step.attempt_count,
                    ModelAttempt.status == "RUNNING",
                )
                .values(
                    status="FAILED",
                    provider_response_id=response.provider_response_id,
                    input_tokens=response.input_tokens,
                    output_tokens=response.output_tokens,
                    latency_ms=response.latency_ms,
                    error_code="stale_outline",
                    error_detail="official outline changed during provider call",
                )
            )
            if (
                workflow_claim.rowcount != 1
                or step_claim.rowcount != 1
                or attempt_claim.rowcount != 1
            ):
                self.session.rollback()
                return False
            self._add_audit(
                workflow.project_id,
                workflow.id,
                "workflow_paused",
                "system",
                {"reason": "stale_outline", "during": "attempt_completion"},
            )
            self.session.commit()
            return True
        except Exception:
            self.session.rollback()
            raise

    def fail_attempt(
        self,
        attempt_id: str,
        error: ProviderError,
        *,
        response: ModelResponse | None = None,
    ) -> GenerationWorkflow:
        if not isinstance(error, ProviderError):
            raise TypeError("attempt failures must be typed ProviderError instances")
        if response is not None:
            self._validate_response(response)
        code, detail, retryable = self._provider_failure(error)
        diagnostic_details = failure_details(error,attempt_id=attempt_id,now=self.clock.now())
        if diagnostic_details['diagnostic']['error_category']=='rate_limit' or diagnostic_details['cooldown_seconds']:
            retryable = False  # Durable pause; no immediate 429 loop or sleeping inside a claim lease.
        now = self._aware_utc(self.clock.now())
        self.session.expire_all()
        attempt = self.session.get(ModelAttempt, attempt_id)
        if attempt is None:
            self.session.rollback()
            raise ValueError("model attempt not found")
        step = self.session.get(WorkflowStep, attempt.step_id)
        workflow = (
            self.session.get(GenerationWorkflow, step.workflow_id)
            if step is not None
            else None
        )
        if (
            step is None
            or workflow is None
            or attempt.status != "RUNNING"
            or attempt.attempt_number != step.attempt_count
            or step.status != "RUNNING"
            or step.lease_owner is None
            or step.lease_expires_at is None
            or step.lease_expires_at <= now
            or workflow.current_position != step.position
        ):
            self.session.rollback()
            raise ValueError("attempt failure conflict")

        protocol_failure_count = (
            step.protocol_failure_count + 1
            if workflow.generation_version == 2 and step.kind == "WRITING"
            else step.attempt_count
        )
        from ainovel.services.memory_first import policy as memory_policy
        if isinstance(error, ResponseFailure) and error.reason == FailureReason.TRUNCATED:
            retryable = False
        capacity_event = self.session.scalar(select(AuditEvent).where(
            AuditEvent.entity_id == attempt.id, AuditEvent.action == 'model_output_capacity'))
        if capacity_event is not None:
            capacity_event.details = {**capacity_event.details,
                'truncated':isinstance(error, ResponseFailure) and error.reason == FailureReason.TRUNCATED,
                'failure_reason':error.reason.value if isinstance(error, ResponseFailure) else code}
        if step.kind == 'SUMMARIZING' and memory_policy(self.session,workflow.id):
            retryable = False  # A failed extraction needs author action, never identical automatic retries.
        from ainovel.services.chapter_retry import has_retry_grant, continuation_requested
        manual_retry = has_retry_grant(self.session, step, attempt.attempt_number)
        if manual_retry:
            target_status = 'PAUSED_ATTEMPTS'
            target_step_status = 'PAUSED'
        elif continuation_requested(self.session, workflow.id):
            target_status = 'PAUSED_PROVIDER'
            target_step_status = 'PAUSED'
        elif retryable and protocol_failure_count < MAX_STEP_ATTEMPTS:
            target_status = workflow.status
            target_step_status = "PENDING"
        elif retryable:
            target_status = "PAUSED_ATTEMPTS"
            target_step_status = "PAUSED"
        else:
            target_status = "PAUSED_PROVIDER"
            target_step_status = "PAUSED"
        self._require_transition(workflow.status, target_status)
        try:
            workflow_claim = self.session.execute(
                update(GenerationWorkflow)
                .where(
                    GenerationWorkflow.id == workflow.id,
                    GenerationWorkflow.status == workflow.status,
                    GenerationWorkflow.revision == workflow.revision,
                    GenerationWorkflow.current_position == step.position,
                )
                .values(
                    status=target_status,
                    actual_input_tokens=GenerationWorkflow.actual_input_tokens
                    + ((response.input_tokens or 0) if response is not None else 0),
                    actual_output_tokens=GenerationWorkflow.actual_output_tokens
                    + ((response.output_tokens or 0) if response is not None else 0),
                    revision=workflow.revision + 1,
                    last_error_code=code,
                    last_error_detail=detail,
                )
            )
            step_claim = self.session.execute(
                update(WorkflowStep)
                .where(
                    WorkflowStep.id == step.id,
                    WorkflowStep.status == "RUNNING",
                    WorkflowStep.revision == step.revision,
                    WorkflowStep.attempt_count == attempt.attempt_number,
                    WorkflowStep.lease_owner == step.lease_owner,
                    WorkflowStep.lease_expires_at == step.lease_expires_at,
                    WorkflowStep.lease_expires_at > now,
                )
                .values(
                    status=target_step_status,
                    protocol_failure_count=(
                        protocol_failure_count
                        if workflow.generation_version == 2
                        and step.kind == "WRITING"
                        else step.protocol_failure_count
                    ),
                    lease_owner=None,
                    lease_expires_at=None,
                    revision=step.revision + 1,
                )
            )
            attempt_claim = self.session.execute(
                update(ModelAttempt)
                .where(
                    ModelAttempt.id == attempt.id,
                    ModelAttempt.step_id == step.id,
                    ModelAttempt.attempt_number == step.attempt_count,
                    ModelAttempt.status == "RUNNING",
                )
                .values(
                    status="FAILED",
                    provider_response_id=(
                        response.provider_response_id if response is not None else None
                    ),
                    input_tokens=(response.input_tokens if response is not None else None),
                    output_tokens=(response.output_tokens if response is not None else None),
                    latency_ms=(response.latency_ms if response is not None else None),
                    error_code=code,
                    error_detail=detail,
                )
            )
            if (
                workflow_claim.rowcount != 1
                or step_claim.rowcount != 1
                or attempt_claim.rowcount != 1
            ):
                raise ValueError("attempt failure conflict")
            if (isinstance(error,ResponseFailure) and error.reason==FailureReason.MEMORY_EVIDENCE
                    and step.kind=='SUMMARIZING' and response is not None
                    and memory_policy(self.session,workflow.id)):
                from ainovel.services.memory_first import MemoryFirstService
                MemoryFirstService(self.session).save_recovery(step,attempt.id,response.structured,
                    getattr(error,'memory_issue',None))
            self._add_audit(workflow.project_id,workflow.id,'llm_call_failed','system',diagnostic_details)
            self.session.commit()
            return workflow
        except Exception:
            self.session.rollback()
            raise

    def approve_plan(self, workflow_id: str, actor: str) -> GenerationWorkflow:
        normalized_actor = actor.strip() if isinstance(actor, str) else ""
        if not normalized_actor:
            raise ValueError("plan decision actor is required")
        self.session.expire_all()
        workflow = self._get_workflow(workflow_id)
        if workflow.status != "AWAITING_PLAN_APPROVAL":
            self.session.rollback()
            raise ValueError("plan approval conflict")
        project = self.session.get(NovelProject, workflow.project_id)
        planning_step = self.session.scalar(
            select(WorkflowStep).where(
                WorkflowStep.workflow_id == workflow.id,
                WorkflowStep.kind == "PLANNING",
                WorkflowStep.ordinal.is_(None),
            )
        )
        plan_artifact = (
            self.session.get(WorkflowArtifact, planning_step.active_artifact_id)
            if planning_step is not None
            and planning_step.active_artifact_id is not None
            else None
        )
        if (
            planning_step is None
            or planning_step.status != "COMPLETED"
            or plan_artifact is None
            or plan_artifact.workflow_id != workflow.id
            or plan_artifact.step_id != planning_step.id
            or plan_artifact.kind != "batch_plan"
        ):
            self.session.rollback()
            raise ValueError("plan approval requires an active plan artifact")
        self._validate_plan_payload(plan_artifact.payload, workflow.requested_chapters)
        if self.session.get(StageWorkflow, workflow.id) is not None:
            validate_stage_plan(self.session, workflow.id, plan_artifact.payload)
        if (
            project is None
            or project.active_workflow_id != workflow.id
            or not self._inputs_are_current(workflow, project)
        ):
            self.session.rollback()
            raise ValueError("plan approval conflict")
        if self.session.scalar(
            select(func.count())
            .select_from(WorkflowStep)
            .where(
                WorkflowStep.workflow_id == workflow.id,
                WorkflowStep.position > 0,
            )
        ):
            self.session.rollback()
            raise ValueError("plan approval conflict")

        self._require_transition(workflow.status, "GENERATING_CHAPTERS")
        try:
            claimed = self.session.execute(
                update(GenerationWorkflow)
                .where(
                    GenerationWorkflow.id == workflow.id,
                    GenerationWorkflow.status == "AWAITING_PLAN_APPROVAL",
                    GenerationWorkflow.revision == workflow.revision,
                    GenerationWorkflow.current_position == planning_step.position,
                )
                .values(
                    status="GENERATING_CHAPTERS",
                    current_position=1,
                    revision=workflow.revision + 1,
                    last_error_code=None,
                    last_error_detail=None,
                )
            )
            if claimed.rowcount != 1:
                raise ValueError("plan approval conflict")
            steps: list[WorkflowStep] = []
            position = 1
            for ordinal in range(1, workflow.requested_chapters + 1):
                steps.append(
                    self._new_step(workflow.id, "WRITING", ordinal, position)
                )
                position += 1
                if workflow.generation_version == 2:
                    steps.append(
                        self._new_step(
                            workflow.id, "VALIDATING_CHAPTER", ordinal, position
                        )
                    )
                    position += 1
                steps.append(
                    self._new_step(workflow.id, "SUMMARIZING", ordinal, position)
                )
                position += 1
            steps.append(self._new_step(workflow.id, "REVIEWING", None, position))
            position += 1
            steps.append(
                self._new_step(
                    workflow.id, "CREATING_CANDIDATE_BATCH", None, position
                )
            )
            self.session.add_all(steps)
            self.session.add(
                PlanDecision(
                    id=str(uuid4()),
                    workflow_id=workflow.id,
                    decision="approved",
                    reason="",
                    actor=normalized_actor,
                )
            )
            self._add_audit(
                workflow.project_id,
                workflow.id,
                "plan_approved",
                normalized_actor,
                {
                    "plan_artifact_id": plan_artifact.id,
                    "requested_chapters": workflow.requested_chapters,
                },
            )
            self.session.commit()
            return workflow
        except Exception:
            self.session.rollback()
            raise

    def reject_plan(
        self, workflow_id: str, reason: str, actor: str, *, _commit: bool = True
    ) -> GenerationWorkflow:
        normalized_reason = reason.strip() if isinstance(reason, str) else ""
        normalized_actor = actor.strip() if isinstance(actor, str) else ""
        if not normalized_reason:
            raise ValueError("rejection reason is required")
        if not normalized_actor:
            raise ValueError("plan decision actor is required")
        self.session.expire_all()
        workflow = self._get_workflow(workflow_id)
        if workflow.status != "AWAITING_PLAN_APPROVAL":
            self.session.rollback()
            raise ValueError("plan rejection conflict")
        self._require_transition(workflow.status, "REJECTED")
        try:
            claimed = self.session.execute(
                update(GenerationWorkflow)
                .where(
                    GenerationWorkflow.id == workflow.id,
                    GenerationWorkflow.status == "AWAITING_PLAN_APPROVAL",
                    GenerationWorkflow.revision == workflow.revision,
                )
                .values(
                    status="REJECTED",
                    revision=workflow.revision + 1,
                    last_error_code=None,
                    last_error_detail=None,
                )
            )
            if claimed.rowcount != 1:
                raise ValueError("plan rejection conflict")
            self.session.execute(
                update(NovelProject)
                .where(
                    NovelProject.id == workflow.project_id,
                    NovelProject.active_workflow_id == workflow.id,
                )
                .values(active_workflow_id=None)
            )
            self.session.add(
                PlanDecision(
                    id=str(uuid4()),
                    workflow_id=workflow.id,
                    decision="rejected",
                    reason=normalized_reason,
                    actor=normalized_actor,
                )
            )
            self._add_audit(
                workflow.project_id,
                workflow.id,
                "plan_rejected",
                normalized_actor,
                {"reason": normalized_reason},
            )
            if _commit:
                self.session.commit()
            else:
                self.session.flush()
            return workflow
        except Exception:
            self.session.rollback()
            raise

    def _reject_plan_in_transaction(self, workflow_id, reason, actor):
        return self.reject_plan(workflow_id, reason, actor, _commit=False)

    def can_resume(self, workflow_id: str) -> bool:
        with self.session.no_autoflush:
            workflow = self.session.get(GenerationWorkflow, workflow_id)
            if workflow is None:
                return False
            try:
                self._resumable_step(workflow)
            except ValueError:
                return False
            return True

    def resume(self, workflow_id: str) -> GenerationWorkflow:
        enforce_cooldown(self.session,workflow_id,self.clock.now())
        self.session.expire_all()
        workflow = self._get_workflow(workflow_id)
        source_status = workflow.status
        try:
            step = self._resumable_step(workflow)
        except ValueError:
            self.session.rollback()
            raise
        target_status = self._workflow_status_for_step(step.kind)
        self._require_transition(workflow.status, target_status)
        from ainovel.services.chapter_retry import has_retry_grant
        unused_retry = has_retry_grant(self.session, step, step.attempt_count + 1)
        try:
            resumable_project = (
                select(NovelProject.id)
                .where(
                    NovelProject.id == workflow.project_id,
                    NovelProject.active_workflow_id == workflow.id,
                    NovelProject.official_outline_version_id
                    == workflow.base_outline_version_id,
                )
                .exists()
            )
            workflow_claim = self.session.execute(
                update(GenerationWorkflow)
                .where(
                    GenerationWorkflow.id == workflow.id,
                    GenerationWorkflow.status == workflow.status,
                    GenerationWorkflow.revision == workflow.revision,
                    GenerationWorkflow.current_position == step.position,
                    resumable_project,
                )
                .values(
                    status=target_status,
                    revision=workflow.revision + 1,
                    last_error_code=None,
                    last_error_detail=None,
                )
            )
            step_claim = self.session.execute(
                update(WorkflowStep)
                .where(
                    WorkflowStep.id == step.id,
                    WorkflowStep.status == "PAUSED",
                    WorkflowStep.revision == step.revision,
                    WorkflowStep.attempt_count == step.attempt_count,
                    or_(unused_retry, (
                        WorkflowStep.protocol_failure_count < MAX_STEP_ATTEMPTS
                        if workflow.generation_version == 2
                        and step.kind == "WRITING"
                        else WorkflowStep.attempt_count < MAX_STEP_ATTEMPTS
                    )),
                    WorkflowStep.active_artifact_id.is_(None),
                    WorkflowStep.lease_owner.is_(None),
                    WorkflowStep.lease_expires_at.is_(None),
                )
                .values(
                    status="PENDING",
                    lease_owner=None,
                    lease_expires_at=None,
                    revision=step.revision + 1,
                )
            )
            if workflow_claim.rowcount != 1 or step_claim.rowcount != 1:
                raise ValueError("workflow resume conflict")
            self._add_audit(
                workflow.project_id,
                workflow.id,
                "workflow_resumed",
                "author",
                {"from_status": source_status, "to_status": target_status},
            )
            self.session.commit()
            return workflow
        except Exception:
            self.session.rollback()
            raise

    def _resumable_step(self, workflow: GenerationWorkflow) -> WorkflowStep:
        from ainovel.services.creation_first import open_blockers
        if open_blockers(self.session, workflow.id):
            raise ValueError('请先在作者介入中心处理下一段依赖的剧情决定')
        from ainovel.services.chapter_retry import has_retry_grant
        from ainovel.services.partial_approval import active_segment
        segment = active_segment(self.session, workflow.id)
        if segment:
            review_step = self.session.get(WorkflowStep, segment.artifact_manifest.get('review_step_id')) if segment.artifact_manifest.get('review_step_id') else None
            if review_step is None or review_step.position != workflow.current_position:
                raise ValueError('an approval segment is pending; finish or cancel its review first')
        project = self.session.get(NovelProject, workflow.project_id)
        step = self.session.scalar(
            select(WorkflowStep).where(
                WorkflowStep.workflow_id == workflow.id,
                WorkflowStep.position == workflow.current_position,
            )
        )
        if workflow.status not in RESUMABLE_WORKFLOW_STATUSES and not (
                workflow.status == 'PAUSED_ATTEMPTS' and step and step.kind == 'PLANNING'
                and has_retry_grant(self.session, step, step.attempt_count+1)):
            raise ValueError('workflow status is not resumable')
        if (
            project is None
            or project.active_workflow_id != workflow.id
            or not self._inputs_are_current(workflow, project)
            or step is None
            or step.status != "PAUSED"
            or step.lease_owner is not None
            or step.lease_expires_at is not None
            or step.active_artifact_id is not None
            or (not has_retry_grant(self.session, step, step.attempt_count + 1) and (
                step.protocol_failure_count >= MAX_STEP_ATTEMPTS
                if workflow.generation_version == 2 and step.kind == "WRITING"
                else step.attempt_count >= MAX_STEP_ATTEMPTS
            ))
        ):
            raise ValueError("workflow cannot be resumed")
        return step

    def reconcile_batch_decision(self, workflow_id: str) -> GenerationWorkflow:
        self.session.expire_all()
        workflow = self._get_workflow(workflow_id)
        from ainovel.services.partial_approval import has_segments, legacy_batch
        # Segment approval commits the workflow state in the same transaction.
        # Historical approved batches must never be mistaken for the current one.
        if workflow.candidate_batch_id is None and has_segments(self.session, workflow.id):
            return workflow
        batch = None
        if workflow.candidate_batch_id is not None:
            batch = self.session.get(WritingBatch, workflow.candidate_batch_id)
        if batch is None:
            batch = legacy_batch(self.session, workflow.id)
        if batch is None:
            self.session.rollback()
            return workflow
        if (
            batch.project_id != workflow.project_id
            or batch.source_workflow_id != workflow.id
        ):
            self.session.rollback()
            raise ValueError("candidate batch does not belong to workflow")

        if batch.status == "approved":
            target_status = "COMPLETED"
            action = "workflow_completed"
        elif batch.status == "rejected":
            target_status = "REJECTED"
            action = "workflow_rejected"
        elif batch.status == "ready_for_review":
            target_status = "AWAITING_CONTENT_APPROVAL"
            action = "candidate_batch_linked"
        elif batch.status == "draft":
            target_status = "CREATING_CANDIDATE_BATCH"
            action = "candidate_batch_linked"
        else:
            self.session.rollback()
            return workflow

        workflow_already_reconciled = (
            workflow.status == target_status
            and workflow.candidate_batch_id == batch.id
        )
        candidate_step = self.session.scalar(
            select(WorkflowStep).where(
                WorkflowStep.workflow_id == workflow.id,
                WorkflowStep.position == workflow.current_position,
                WorkflowStep.kind == "CREATING_CANDIDATE_BATCH",
            )
        )
        if (
            batch.status == "ready_for_review"
            and workflow_already_reconciled
            and candidate_step is not None
            and candidate_step.status == "COMPLETED"
            and candidate_step.active_artifact_id is None
            and candidate_step.lease_owner is None
            and candidate_step.lease_expires_at is None
        ):
            self.session.rollback()
            return workflow
        if workflow.status in TERMINAL_WORKFLOW_STATUSES:
            if workflow_already_reconciled:
                self.session.rollback()
                return workflow
            self.session.rollback()
            raise ValueError("terminal workflow conflicts with batch decision")
        paused_candidate_decision = (
            workflow.status == "PAUSED_STALE_VERSION"
            and batch.status in {"approved", "rejected"}
            and candidate_step is not None
            and candidate_step.status == "PAUSED"
            and candidate_step.active_artifact_id is None
            and candidate_step.lease_owner is None
            and candidate_step.lease_expires_at is None
        )
        # Only a persisted Phase 1 decision may close a stale candidate pause.
        # This does not make paused workflows resumable or bypass either gate.
        if not paused_candidate_decision:
            self._require_transition(workflow.status, target_status)
        should_update_step = (
            batch.status != "draft"
            and candidate_step is not None
            and (candidate_step.status in {"PENDING", "RUNNING"} or paused_candidate_decision)
        )
        if workflow_already_reconciled and not should_update_step:
            self.session.rollback()
            return workflow
        try:
            workflow_claim = self.session.execute(
                update(GenerationWorkflow)
                .where(
                    GenerationWorkflow.id == workflow.id,
                    GenerationWorkflow.status == workflow.status,
                    GenerationWorkflow.revision == workflow.revision,
                    GenerationWorkflow.current_position == workflow.current_position,
                    select(WritingBatch.id).where(
                        WritingBatch.id == batch.id,
                        WritingBatch.project_id == workflow.project_id,
                        WritingBatch.source_workflow_id == workflow.id,
                        WritingBatch.status == batch.status,
                    ).exists(),
                )
                .values(
                    status=target_status,
                    candidate_batch_id=batch.id,
                    revision=workflow.revision + 1,
                    last_error_code=None,
                    last_error_detail=None,
                )
            )
            if workflow_claim.rowcount != 1:
                raise ValueError("batch reconciliation conflict")
            if should_update_step:
                assert candidate_step is not None
                step_predicates = [
                    WorkflowStep.id == candidate_step.id,
                    WorkflowStep.workflow_id == workflow.id,
                    WorkflowStep.status == candidate_step.status,
                    WorkflowStep.revision == candidate_step.revision,
                    WorkflowStep.active_artifact_id.is_(None),
                ]
                if candidate_step.status == "RUNNING":
                    step_predicates.extend(
                        [
                            WorkflowStep.lease_owner == candidate_step.lease_owner,
                            WorkflowStep.lease_expires_at
                            == candidate_step.lease_expires_at,
                        ]
                    )
                else:
                    step_predicates.extend(
                        [
                            WorkflowStep.lease_owner.is_(None),
                            WorkflowStep.lease_expires_at.is_(None),
                        ]
                    )
                step_claim = self.session.execute(
                    update(WorkflowStep)
                    .where(*step_predicates)
                    .values(
                        status="COMPLETED",
                        lease_owner=None,
                        lease_expires_at=None,
                        revision=candidate_step.revision + 1,
                    )
                )
                if step_claim.rowcount != 1:
                    raise ValueError("batch reconciliation conflict")
            if target_status in {"COMPLETED", "REJECTED"}:
                self.session.execute(
                    update(NovelProject)
                    .where(
                        NovelProject.id == workflow.project_id,
                        NovelProject.active_workflow_id == workflow.id,
                    )
                    .values(active_workflow_id=None)
                )
            if not workflow_already_reconciled:
                self._add_audit(
                    workflow.project_id,
                    workflow.id,
                    action,
                    "system",
                    {"candidate_batch_id": batch.id, "batch_status": batch.status},
                )
            self.session.commit()
            return workflow
        except Exception:
            self.session.rollback()
            raise

    def can_cancel(self, workflow_id: str) -> bool:
        with self.session.no_autoflush:
            workflow = self.session.get(GenerationWorkflow, workflow_id)
            if workflow is None:
                return False
            return self.session.scalar(
                select(GenerationWorkflow.id).where(
                    GenerationWorkflow.id == workflow.id,
                    *self._cancel_predicates(workflow),
                )
            ) is not None

    def _cancel_predicates(self, workflow: GenerationWorkflow) -> tuple:
        from ainovel.services.partial_approval import has_segments, active_segment
        batches = select(WritingBatch.id).where(WritingBatch.source_workflow_id == workflow.id)
        if has_segments(self.session, workflow.id):
            if active_segment(self.session, workflow.id):
                return (False,)
            batches = batches.where(WritingBatch.status.in_(('draft','ready_for_review')))
        return (
            GenerationWorkflow.status.in_(
                [status for status in WORKFLOW_STATUSES if status.startswith("PAUSED_")]
            ),
            GenerationWorkflow.candidate_batch_id.is_(None),
            ~batches.exists(),
            select(NovelProject.id).where(
                NovelProject.id == workflow.project_id,
                NovelProject.active_workflow_id == workflow.id,
                NovelProject.active_batch_id.is_(None),
            ).exists(),
        )

    def cancel(self, workflow_id: str, actor: str) -> GenerationWorkflow:
        if not isinstance(actor, str) or not actor.strip():
            raise ValueError("cancel actor is required")
        self.session.expire_all()
        workflow = self._get_workflow(workflow_id)
        try:
            cancelled = self.session.execute(
                update(GenerationWorkflow).where(
                    GenerationWorkflow.id == workflow.id,
                    GenerationWorkflow.revision == workflow.revision,
                    *self._cancel_predicates(workflow),
                ).values(status="CANCELLED", revision=workflow.revision + 1)
            )
            if cancelled.rowcount != 1:
                raise ValueError("cancel conflict: owner changed or candidate requires batch decision")
            released = self.session.execute(
                update(NovelProject).where(
                    NovelProject.id == workflow.project_id,
                    NovelProject.active_workflow_id == workflow.id,
                    NovelProject.active_batch_id.is_(None),
                ).values(active_workflow_id=None)
            )
            if released.rowcount != 1:
                raise ValueError("cancel owner conflict")
            from ainovel.services.character_memory import CharacterMemoryService
            body_ids=list(self.session.scalars(select(WorkflowArtifact.id).where(
                WorkflowArtifact.workflow_id==workflow.id,WorkflowArtifact.kind=='chapter_draft')))
            CharacterMemoryService(self.session).invalidate(body_ids,actor.strip())
            self._add_audit(workflow.project_id, workflow.id, "workflow_cancelled", actor.strip(), {})
            self.session.commit()
            return workflow
        except Exception:
            self.session.rollback()
            raise

    def _stage_current_predicate(self, workflow_id):
        from ainovel.services.partial_approval import approved_through
        submitted = approved_through(self.session, workflow_id)
        mapped = select(StageWorkflow.workflow_id).where(StageWorkflow.workflow_id == workflow_id).exists()
        valid = (select(StageWorkflow.workflow_id)
                 .join(StoryStage, StoryStage.id == StageWorkflow.stage_id)
                 .join(StageRoadmapVersion, StageRoadmapVersion.id == StageWorkflow.roadmap_id)
                 .join(NovelProject, NovelProject.id == StoryStage.project_id)
                 .where(StageWorkflow.workflow_id == workflow_id,
                        StoryStage.approved_roadmap_id == StageWorkflow.roadmap_id,
                        StoryStage.confirmed_chapters == StageWorkflow.confirmed_start + submitted,
                        StageRoadmapVersion.status == "APPROVED",
                        NovelProject.current_constitution_version_id == StageRoadmapVersion.constitution_version_id)
                 .exists())
        return or_(~mapped, valid)

    def _inputs_are_current(self, workflow, project):
        return (project.official_outline_version_id == workflow.base_outline_version_id
                and bool(self.session.scalar(select(self._stage_current_predicate(workflow.id)))))

    def _read_valid_start_state(self, project_id: str) -> tuple[str, str]:
        self.session.expire_all()
        project = self.session.get(NovelProject, project_id)
        if project is None:
            raise ValueError("project not found")
        if project.active_batch_id is not None:
            raise ValueError("project already has an active batch")
        if project.active_workflow_id is not None:
            raise ValueError("project already has an active workflow")
        if project.current_constitution_version_id is None:
            raise ValueError("project requires an approved constitution")
        constitution = self.session.scalar(
            select(ConstitutionVersion).where(
                ConstitutionVersion.id == project.current_constitution_version_id,
                ConstitutionVersion.project_id == project.id,
                ConstitutionVersion.author_approved.is_(True),
            )
        )
        if constitution is None:
            raise ValueError("project requires an approved constitution")
        if project.official_outline_version_id is None:
            raise ValueError("project requires a current official outline")
        outline = self.session.scalar(
            select(OutlineVersion).where(
                OutlineVersion.id == project.official_outline_version_id,
                OutlineVersion.project_id == project.id,
                OutlineVersion.status == "official",
            )
        )
        if outline is None:
            raise ValueError("project requires a current official outline")
        return constitution.id, outline.id

    def _raise_start_conflict(self, project_id: str) -> None:
        self.session.expire_all()
        project = self.session.get(NovelProject, project_id)
        if project is None:
            self.session.rollback()
            raise ValueError("project not found")
        if project.active_workflow_id is not None:
            self.session.rollback()
            raise ValueError("project already has an active workflow")
        if project.active_batch_id is not None:
            self.session.rollback()
            raise ValueError("project already has an active batch")
        self.session.rollback()
        raise ValueError("project state changed before workflow ownership")

    @staticmethod
    def _validate_start_arguments(
        provider_name: str,
        model_name: str,
        requested_chapters: int,
        budgets: WorkflowBudgets,
    ) -> None:
        if provider_name not in PROVIDER_NAMES:
            raise ValueError("unknown provider")
        if not isinstance(model_name, str) or not model_name.strip():
            raise ValueError("model name is required")
        if type(requested_chapters) is not int or not 1 <= requested_chapters <= 5:
            raise ValueError("requested chapters must be between 1 and 5")
        if not isinstance(budgets, WorkflowBudgets) or any(
            type(getattr(budgets, field.name)) is not int
            or getattr(budgets, field.name) <= 0
            for field in fields(WorkflowBudgets)
        ):
            raise ValueError("workflow budgets must be positive integers")

    @staticmethod
    def _prompt_parameters(
        budgets: WorkflowBudgets,
    ) -> dict[str, dict[str, object]]:
        return {
            "batch_planner": {
                "max_input_tokens": budgets.planner_input,
                "max_output_tokens": budgets.planner_output,
            },
            "chapter_writer": {
                "max_input_tokens": budgets.writer_input,
                "max_output_tokens": budgets.writer_output,
            },
            "chapter_summarizer": {
                "max_input_tokens": budgets.summarizer_input,
                "max_output_tokens": budgets.summarizer_output,
            },
            "batch_reviewer": {
                "max_input_tokens": budgets.reviewer_input,
                "max_output_tokens": budgets.reviewer_output,
            },
        }

    @classmethod
    def _v2_prompt_parameters(
        cls, budgets: WorkflowBudgets
    ) -> dict[str, dict[str, object]]:
        parameters = cls._prompt_parameters(budgets)
        parameters["chapter_coverage_reviewer"] = {
            "max_input_tokens": budgets.reviewer_input,
            "max_output_tokens": budgets.reviewer_output,
        }
        return parameters

    def _pause_stale_workflow(
        self, workflow: GenerationWorkflow, step: WorkflowStep
    ) -> None:
        self._require_transition(workflow.status, "PAUSED_STALE_VERSION")
        workflow_claim = self.session.execute(
            update(GenerationWorkflow)
            .where(
                GenerationWorkflow.id == workflow.id,
                GenerationWorkflow.status == workflow.status,
                GenerationWorkflow.revision == workflow.revision,
                GenerationWorkflow.current_position == step.position,
            )
            .values(
                status="PAUSED_STALE_VERSION",
                revision=workflow.revision + 1,
                last_error_code="stale_outline",
                last_error_detail="the official outline changed after workflow start",
            )
        )
        step_claim = self.session.execute(
            update(WorkflowStep)
            .where(
                WorkflowStep.id == step.id,
                WorkflowStep.status == step.status,
                WorkflowStep.revision == step.revision,
            )
            .values(
                status="PAUSED",
                lease_owner=None,
                lease_expires_at=None,
                revision=step.revision + 1,
            )
        )
        if workflow_claim.rowcount != 1 or step_claim.rowcount != 1:
            self.session.rollback()
            return
        self._add_audit(
            workflow.project_id,
            workflow.id,
            "workflow_paused",
            "system",
            {"reason": "stale_outline"},
        )
        self.session.commit()

    def _pause_attempt_exhaustion(
        self, workflow: GenerationWorkflow, step: WorkflowStep
    ) -> None:
        self._require_transition(workflow.status, "PAUSED_ATTEMPTS")
        workflow_claim = self.session.execute(
            update(GenerationWorkflow)
            .where(
                GenerationWorkflow.id == workflow.id,
                GenerationWorkflow.status == workflow.status,
                GenerationWorkflow.revision == workflow.revision,
            )
            .values(
                status="PAUSED_ATTEMPTS",
                revision=workflow.revision + 1,
                last_error_code="attempts_exhausted",
                last_error_detail="maximum model attempts reached",
            )
        )
        step_claim = self.session.execute(
            update(WorkflowStep)
            .where(
                WorkflowStep.id == step.id,
                WorkflowStep.status == "RUNNING",
                WorkflowStep.revision == step.revision,
                WorkflowStep.attempt_count == step.attempt_count,
            )
            .values(
                status="PAUSED",
                lease_owner=None,
                lease_expires_at=None,
                revision=step.revision + 1,
            )
        )
        if workflow_claim.rowcount != 1 or step_claim.rowcount != 1:
            self.session.rollback()
            raise ValueError("maximum attempt pause conflict")
        self.session.commit()

    def _pause_workflow_budget_exhaustion(
        self, workflow: GenerationWorkflow, step: WorkflowStep
    ) -> None:
        self._require_transition(workflow.status, "PAUSED_ATTEMPTS")
        workflow_claim = self.session.execute(
            update(GenerationWorkflow)
            .where(
                GenerationWorkflow.id == workflow.id,
                GenerationWorkflow.status == workflow.status,
                GenerationWorkflow.revision == workflow.revision,
                GenerationWorkflow.current_position == step.position,
            )
            .values(
                status="PAUSED_ATTEMPTS",
                revision=workflow.revision + 1,
                last_error_code="workflow_budget_exhausted",
                last_error_detail="workflow model call or token budget exhausted",
            )
        )
        step_claim = self.session.execute(
            update(WorkflowStep)
            .where(
                WorkflowStep.id == step.id,
                WorkflowStep.status == "RUNNING",
                WorkflowStep.revision == step.revision,
                WorkflowStep.attempt_count == step.attempt_count,
            )
            .values(
                status="PAUSED",
                lease_owner=None,
                lease_expires_at=None,
                revision=step.revision + 1,
            )
        )
        if workflow_claim.rowcount != 1 or step_claim.rowcount != 1:
            self.session.rollback()
            raise ValueError("workflow budget pause conflict")
        self.session.commit()

    def _step_token_budget(
        self, workflow: GenerationWorkflow, step: WorkflowStep, *, capabilities=None
    ) -> tuple[int, int]:
        from ainovel.services.output_capacity import step_output
        input_limit, ceiling = self._configured_step_token_budget(workflow, step)
        if capabilities is None and workflow.model_profile_version_id:
            from types import SimpleNamespace
            from ainovel.models import ModelProfileVersion
            profile = self.session.get(ModelProfileVersion, workflow.model_profile_version_id)
            if profile is not None and profile.model_name == workflow.model_name:
                capabilities = SimpleNamespace(context_window=profile.context_limit,max_output_tokens=profile.output_limit)
        if capabilities is None and workflow.provider_name == 'fake':
            from ainovel.providers.fake import FakeProvider
            capabilities = FakeProvider([]).capabilities(workflow.model_name)
        output = step_output(self.session, workflow, step, ceiling,
            model_limit=capabilities.max_output_tokens if capabilities else None, strict=False)
        if capabilities is not None:
            from ainovel.context.budget import effective_input_capacity
            try:
                input_limit = effective_input_capacity(input_limit, capabilities.context_window, output)
            except ValueError:
                pass  # Request builder reports the specific context-capacity failure.
        return input_limit, output

    def _configured_step_token_budget(
        self, workflow: GenerationWorkflow, step: WorkflowStep
    ) -> tuple[int, int]:
        if step.kind == 'AUTHOR_EDIT':
            return workflow.writer_input_tokens, min(workflow.writer_output_tokens, 16000)
        if step.kind in {'VALIDATING_CHAPTER','EXTRACTING_CHARACTERS','CORRECTING'}:
            from ainovel.models.prompt import WorkflowPromptSnapshot
            snapshot = self.session.scalar(select(WorkflowPromptSnapshot).where(
                WorkflowPromptSnapshot.workflow_id == workflow.id,
                WorkflowPromptSnapshot.role == {'VALIDATING_CHAPTER':'chapter_coverage_reviewer',
                    'EXTRACTING_CHARACTERS':'character_extractor','CORRECTING':'summary_corrector'}[step.kind]))
            if snapshot is not None:
                values = tuple(snapshot.parameters.get(k) for k in ('max_input_tokens', 'max_output_tokens'))
                if step.kind == 'CORRECTING' and not snapshot.parameters.get('output_capacity_v1'):
                    from ainovel.agents.correction_policy import CORRECTION_OUTPUT_TOKENS
                    values = values[0], CORRECTION_OUTPUT_TOKENS
                if any(type(v) is not int or v <= 0 for v in values):
                    raise ValueError('invalid chapter coverage token budget')
                return values
        if step.kind == "PLANNING":
            return workflow.planner_input_tokens, workflow.planner_output_tokens
        if step.kind == "WRITING":
            return workflow.writer_input_tokens, workflow.writer_output_tokens
        if step.kind in {"SUMMARIZING", "EXTRACTING_CHARACTERS"}:
            return workflow.summarizer_input_tokens, workflow.summarizer_output_tokens
        if step.kind == "CORRECTING":
            from ainovel.agents.correction_policy import CORRECTION_OUTPUT_TOKENS
            return workflow.reviewer_input_tokens, CORRECTION_OUTPUT_TOKENS
        if step.kind in {"VALIDATING_CHAPTER", "REVIEWING"}:
            return workflow.reviewer_input_tokens, workflow.reviewer_output_tokens
        raise ValueError("workflow step has no model token budget")

    def _completion_transition(
        self,
        workflow: GenerationWorkflow,
        step: WorkflowStep,
        artifact: _ArtifactValues,
        finalize_step: bool,
    ) -> tuple[str, int, str, bool]:
        if not finalize_step:
            return workflow.status, step.position, "PENDING", False
        if step.kind in {'CORRECTING','EXTRACTING_CHARACTERS','AUTHOR_EDIT'}:
            return 'PAUSED_AUTHOR_CONFIRMATION',step.position,'COMPLETED',True
        from ainovel.services.author_edits import recheck_transition
        author_transition = recheck_transition(self.session, workflow, step)
        if author_transition is not None:
            return author_transition
        if step.kind == "REVIEWING" and (
            artifact.payload.get("passed") is not True
            or bool(artifact.payload.get("evidence_queries"))
        ):
            return "PAUSED_REVIEW", step.position, "PAUSED", True
        if step.kind == "PLANNING":
            return "AWAITING_PLAN_APPROVAL", step.position, "COMPLETED", True
        next_step = self.session.scalar(
            select(WorkflowStep).where(
                WorkflowStep.workflow_id == workflow.id,
                WorkflowStep.position == step.position + 1,
            )
        )
        if next_step is None:
            raise ValueError("workflow step sequence is incomplete")
        expected_after_writing = (
            "VALIDATING_CHAPTER"
            if workflow.generation_version == 2
            else "SUMMARIZING"
        )
        if step.kind == "WRITING" and (
            next_step.kind != expected_after_writing
            or next_step.ordinal != step.ordinal
        ):
            raise ValueError("workflow step sequence is invalid")
        if step.kind == "WRITING":
            return "GENERATING_CHAPTERS", next_step.position, "COMPLETED", True
        if step.kind == "VALIDATING_CHAPTER":
            if next_step.kind != "SUMMARIZING" or next_step.ordinal != step.ordinal:
                raise ValueError("workflow step sequence is invalid")
            if not coverage_is_valid(self.session, step, artifact.payload):
                return "PAUSED_REVIEW", step.position, "PAUSED", True
            return "GENERATING_CHAPTERS", next_step.position, "COMPLETED", True
        if step.kind == "SUMMARIZING" and next_step.kind == "WRITING":
            return "GENERATING_CHAPTERS", next_step.position, "COMPLETED", True
        if step.kind == "SUMMARIZING" and next_step.kind == "REVIEWING":
            return "REVIEWING_BATCH", next_step.position, "COMPLETED", True
        if step.kind == "REVIEWING" and next_step.kind == "CREATING_CANDIDATE_BATCH":
            return "CREATING_CANDIDATE_BATCH", next_step.position, "COMPLETED", True
        raise ValueError("workflow step sequence is invalid")

    def _artifact_values(
        self,
        workflow: GenerationWorkflow,
        step: WorkflowStep,
        artifact: BaseModel | Mapping[str, object],
        *, apply_local_edits: bool = True,
    ) -> _ArtifactValues:
        expected_kind = STEP_RESULT_KINDS.get(step.kind)
        if workflow.generation_version == 2 and step.kind == "WRITING":
            expected_kind = "chapter_work_draft"
        if expected_kind is None:
            raise ValueError("workflow step does not accept model artifacts")
        if isinstance(artifact, BaseModel):
            raw_payload: object = artifact.model_dump(
                mode="json", exclude_unset=step.kind == "VALIDATING_CHAPTER"
            )
            kind: object = expected_kind
            ordinal: object = step.ordinal
            text_content: object = None
            visible_char_count: object = None
        elif isinstance(artifact, Mapping):
            if "kind" in artifact or "payload" in artifact:
                kind = artifact.get("kind")
                raw_payload = artifact.get("payload")
                ordinal = artifact.get("ordinal", step.ordinal)
                text_content = artifact.get("text_content")
                visible_char_count = artifact.get("visible_char_count")
            else:
                kind = expected_kind
                raw_payload = artifact
                ordinal = step.ordinal
                text_content = None
                visible_char_count = None
        else:
            raise TypeError("artifact must be a Pydantic model or mapping")
        if kind != expected_kind:
            raise ValueError("artifact kind does not match workflow step")
        if not isinstance(raw_payload, Mapping):
            raise ValueError("artifact payload must be a mapping")
        if ordinal != step.ordinal:
            raise ValueError("artifact ordinal does not match workflow step")
        payload = deepcopy(dict(raw_payload))
        try:
            schemas = (
                V2_AGENT_SCHEMAS
                if workflow.generation_version == 2
                else AGENT_SCHEMAS
            )
            if step.kind=='AUTHOR_EDIT':
                from ainovel.services.author_edits import AuthorEditService, proposal_schema
                schema=proposal_schema(self.session,step.id)
                AuthorEditService(self.session).validate(step.id, payload)
            elif step.kind=='CORRECTING':
                from ainovel.agents.correction_contracts import CorrectionProposal
                schema=CorrectionProposal
            elif step.kind=='EXTRACTING_CHARACTERS':
                from ainovel.agents.correction_contracts import CharacterExtraction
                schema=CharacterExtraction
            else:
                schema = planning_schema_for_workflow(self.session, workflow.id) if step.kind == 'PLANNING' else schemas[STEP_PROMPT_ROLES[step.kind]]
            from ainovel.services.creation_first import enabled, prepare_review
            if enabled(self.session, workflow.id):
                from ainovel.agents.creation_first import CreativeDraft, LightReview
                if step.kind == 'WRITING':
                    schema = CreativeDraft
                elif step.kind == 'VALIDATING_CHAPTER':
                    schema = LightReview
                    if apply_local_edits:
                        payload = prepare_review(self.session, workflow, step, payload)
            if step.kind=='SUMMARIZING':
                from ainovel.services.character_memory import character_snapshot
                if character_snapshot(self.session,workflow.id):
                    from ainovel.agents.correction_contracts import ChapterSummaryWithCharacters
                    schema=ChapterSummaryWithCharacters
                from ainovel.agents.memory_first import StoredMemory, is_memory_patch
                if is_memory_patch(payload.get('state_delta')):
                    schema=StoredMemory
            payload = schema.model_validate(
                payload
            ).model_dump(mode="json", exclude_unset=step.kind == "VALIDATING_CHAPTER")
            if step.kind == 'PLANNING' and self.session.get(StageWorkflow, workflow.id) is not None:
                validate_stage_plan(self.session, workflow.id, payload)
        except (KeyError, ValueError, TypeError):
            raise ValueError("artifact payload failed validation") from None
        if step.kind == "WRITING":
            canonical_text = payload["body"]
            canonical_visible_count = count_visible_characters(canonical_text)
        elif step.kind == "SUMMARIZING":
            canonical_text = payload["summary"]
            canonical_visible_count = None
        else:
            canonical_text = None
            canonical_visible_count = None
        if (
            text_content is not None
            and text_content != canonical_text
            or visible_char_count is not None
            and visible_char_count != canonical_visible_count
        ):
            raise ValueError("artifact metadata does not match payload")
        text_content = canonical_text
        visible_char_count = canonical_visible_count
        if text_content is not None:
            content_hash = sha256(text_content.encode("utf-8")).hexdigest()
        else:
            canonical = json.dumps(
                {
                    "kind": kind,
                    "ordinal": ordinal,
                    "text_content": text_content,
                    "payload": payload,
                    "visible_char_count": visible_char_count,
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
            content_hash = sha256(canonical.encode("utf-8")).hexdigest()
        return _ArtifactValues(
            kind=expected_kind,
            ordinal=step.ordinal,
            text_content=text_content,
            payload=payload,
            visible_char_count=visible_char_count,
            content_hash=content_hash,
        )

    @staticmethod
    def _validate_response(response: ModelResponse) -> None:
        if not isinstance(response, ModelResponse):
            raise TypeError("response must be a ModelResponse")
        for value in (response.input_tokens, response.output_tokens):
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError("response token usage is invalid")
        if type(response.latency_ms) is not int or response.latency_ms < 0:
            raise ValueError("response latency is invalid")

    @staticmethod
    def _provider_failure(error: ProviderError) -> tuple[str, str, bool]:
        from ainovel.services.output_capacity import OutputCapacityBlocked, BLOCKED_MESSAGE
        if isinstance(error, OutputCapacityBlocked):
            return 'output_capacity_exhausted', BLOCKED_MESSAGE, False
        if isinstance(error, ProviderTimeout) and error.source in {'client', 'upstream'}:
            from ainovel.providers.diagnostics import failure_code_detail
            code = safe_failure_code(error)
            return code, failure_code_detail(code), False
        if isinstance(error, ResponseFailure):
            if error.reason in {FailureReason.QUOTA, FailureReason.PROVIDER_API, FailureReason.RATE_LIMIT, FailureReason.TEMPORARY, FailureReason.HTTP}:
                retryable = error.reason in {FailureReason.RATE_LIMIT, FailureReason.TEMPORARY}
                return safe_failure_code(error), safe_failure_detail(error), retryable
            return "provider_protocol", safe_failure_detail(error), True
        for error_type, code, detail, retryable in _SAFE_PROVIDER_FAILURES:
            if isinstance(error, error_type):
                return code, detail, retryable
        return "provider_error", "provider request failed", False

    @staticmethod
    def _validate_plan_payload(payload: Mapping[str, Any], expected_count: int) -> None:
        chapters = payload.get("chapters")
        if not isinstance(chapters, list) or len(chapters) != expected_count:
            raise ValueError("active plan artifact has invalid chapter count")
        if [chapter.get("ordinal") for chapter in chapters if isinstance(chapter, dict)] != list(
            range(1, expected_count + 1)
        ):
            raise ValueError("active plan artifact has invalid ordinals")

    @staticmethod
    def _workflow_status_for_step(kind: str) -> str:
        if kind == "PLANNING":
            return "PLANNING"
        if kind in {"WRITING", "VALIDATING_CHAPTER", "SUMMARIZING"}:
            return "GENERATING_CHAPTERS"
        if kind in {"REVIEWING", "CORRECTING", "EXTRACTING_CHARACTERS", "AUTHOR_EDIT"}:
            return "REVIEWING_BATCH"
        if kind == "CREATING_CANDIDATE_BATCH":
            return "CREATING_CANDIDATE_BATCH"
        raise ValueError("unknown workflow step kind")

    @staticmethod
    def _new_step(
        workflow_id: str, kind: str, ordinal: int | None, position: int
    ) -> WorkflowStep:
        return WorkflowStep(
            id=str(uuid4()),
            workflow_id=workflow_id,
            kind=kind,
            ordinal=ordinal,
            position=position,
            status="PENDING",
            attempt_count=0,
            revision=1,
        )

    @staticmethod
    def _require_transition(source: str, target: str) -> None:
        if target not in _ALLOWED_WORKFLOW_TRANSITIONS.get(source, frozenset()):
            raise ValueError(f"workflow transition is not allowed: {source} -> {target}")

    def _get_workflow(self, workflow_id: str) -> GenerationWorkflow:
        workflow = self.session.get(GenerationWorkflow, workflow_id)
        if workflow is None:
            self.session.rollback()
            raise ValueError("workflow not found")
        return workflow

    def _add_audit(
        self,
        project_id: str,
        workflow_id: str,
        action: str,
        actor: str,
        details: dict[str, object],
    ) -> None:
        self.session.add(
            AuditEvent(
                id=str(uuid4()),
                project_id=project_id,
                entity_type="generation_workflow",
                entity_id=workflow_id,
                action=action,
                actor=actor,
                details=deepcopy(details),
            )
        )

    @staticmethod
    def _aware_utc(value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("workflow clock requires a timezone-aware datetime")
        return value.astimezone(timezone.utc)
