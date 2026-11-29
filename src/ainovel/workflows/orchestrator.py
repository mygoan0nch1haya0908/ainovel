from __future__ import annotations
from ainovel.providers.diagnostics import FailureReason, ResponseFailure

from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import json
from math import isfinite
import re
from typing import Any
from uuid import uuid4

from pydantic import BaseModel
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from ainovel.agents.contracts import (
    BatchPlanDraft,
    BatchPlanDraftV2,
    BatchReview,
    ChapterCoverage,
    ChapterDraft,
    ChapterPlan,
    ChapterPlanV2,
    ChapterSummaryDelta,
    WorkChapterDraft,
)
from ainovel.agents.prompts import V2_AGENT_SCHEMAS, workflow_prompt
from ainovel.agents.runner import AgentRunner
from ainovel.context import RequiredContextOverflow, effective_input_capacity
from ainovel.models.batch import Chapter, WritingBatch
from ainovel.models.context import ContextPacket, ContextPacketItem, ContextSource
from ainovel.models.outline import OutlineNode
from ainovel.models.project import ConstitutionVersion, NovelProject
from ainovel.models.prompt import WorkflowPromptSnapshot
from ainovel.models.workflow import (
    ChapterDraftRepair,
    GenerationWorkflow,
    PlanDecision,
    WorkflowArtifact,
    WorkflowStep,
)
from ainovel.providers.contracts import (
    ModelProvider,
    ModelRequest,
    ModelResponse,
    ProviderError,
    ProviderProtocolError,
    ProviderUnavailable,
)
from ainovel.providers.registry import ProviderRegistry
from ainovel.services.provider_resolution import ProviderResolver
from ainovel.services.batches import BatchService
from ainovel.services.context import (
    EXCERPT_SOURCE_TYPES,
    MAX_L7_VISIBLE_CHARACTERS,
    SOURCE_LAYERS,
    ContextBuilder,
    ContextIndexService,
    ContextService,
)
from ainovel.services.counting import count_visible_characters
from ainovel.services.draft_repair import (
    DraftRepairService,
    coverage_is_valid,
    repair_payload,
)
from ainovel.services.prompts import PromptService
from ainovel.services.workflows import (
    EXECUTABLE_WORKFLOW_STATUSES,
    STEP_PROMPT_ROLES,
    STEP_RESULT_KINDS,
    Clock,
    StaleOutlineCompletion,
    SystemClock,
    WorkflowService,
)

_RESULT_BY_STEP: dict[str, type[BaseModel]] = {
    "PLANNING": BatchPlanDraft,
    "WRITING": ChapterDraft,
    "SUMMARIZING": ChapterSummaryDelta,
    "REVIEWING": BatchReview,
    "VALIDATING_CHAPTER": ChapterCoverage,
}
_WAITING_FOR = {
    "AWAITING_PLAN_APPROVAL": "plan_approval",
    "AWAITING_CONTENT_APPROVAL": "content_approval",
    "PAUSED_PROVIDER": "provider",
    "PAUSED_CONTEXT_OVERFLOW": "context_budget",
    "PAUSED_ATTEMPTS": "attempts",
    "PAUSED_AUTHOR_CONFIRMATION": "author_continue",
    "PAUSED_REVIEW": "review",
    "PAUSED_STALE_VERSION": "stale_outline",
}


@dataclass(frozen=True)
class AdvanceResult:
    workflow_id: str
    status: str
    completed_step: str | None
    waiting_for: str | None
    candidate_batch_id: str | None


def _canonical_json(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def digest_request(request: ModelRequest) -> str:
    if not isinstance(request, ModelRequest):
        raise TypeError("request must be a ModelRequest")
    return sha256(_canonical_json(asdict(request)).encode("utf-8")).hexdigest()


class WorkflowOrchestrator:
    def __init__(
        self,
        session_factory: Callable[[], Session],
        provider_registry: ProviderRegistry,
        runner: AgentRunner,
        context_service: Callable[[Session], ContextService] = ContextService,
        prompt_service: Callable[[Session], PromptService] = PromptService,
        *,
        clock: Clock | None = None,
        worker_id: str | None = None,
        request_timeout_seconds: float = 60.0,
        writer_request_timeout_seconds: float | None = None,
        coverage_request_timeout_seconds: float | None = None,
        summary_request_timeout_seconds: float | None = None,
        provider_resolver: ProviderResolver | None = None,
    ) -> None:
        if (
            isinstance(request_timeout_seconds, bool)
            or not isinstance(request_timeout_seconds, (int, float))
            or not isfinite(request_timeout_seconds)
            or not 0 < request_timeout_seconds < 300
        ):
            raise ValueError(
                "request timeout must be positive and below the 300-second claim lease"
            )
        self._session_factory = session_factory
        self._registry = provider_registry
        self._provider_resolver = provider_resolver or ProviderResolver(session_factory, provider_registry)
        self._runner = runner
        self._context_service_factory = context_service
        self._prompt_service_factory = prompt_service
        self._clock = clock or SystemClock()
        self._worker_id = worker_id or f"orchestrator-{uuid4()}"
        self._request_timeout_seconds = float(request_timeout_seconds)
        writer_timeout = request_timeout_seconds if writer_request_timeout_seconds is None else writer_request_timeout_seconds
        if (isinstance(writer_timeout, bool) or not isinstance(writer_timeout, (int, float))
                or not isfinite(writer_timeout) or not 0 < writer_timeout <= 900):
            raise ValueError('writer request timeout must be positive and at most 900 seconds')
        self._writer_request_timeout_seconds = float(writer_timeout)
        coverage_timeout = request_timeout_seconds if coverage_request_timeout_seconds is None else coverage_request_timeout_seconds
        if (isinstance(coverage_timeout, bool) or not isinstance(coverage_timeout, (int, float))
                or not isfinite(coverage_timeout) or not 0 < coverage_timeout <= 600):
            raise ValueError('coverage request timeout must be positive and at most 600 seconds')
        self._coverage_request_timeout_seconds = float(coverage_timeout)
        summary_timeout = request_timeout_seconds if summary_request_timeout_seconds is None else summary_request_timeout_seconds
        if (isinstance(summary_timeout, bool) or not isinstance(summary_timeout, (int, float))
                or not isfinite(summary_timeout) or not 0 < summary_timeout <= 600):
            raise ValueError('summary request timeout must be positive and at most 600 seconds')
        self._summary_request_timeout_seconds = float(summary_timeout)
        self._providers: dict[tuple[str, str, str], ModelProvider] = {}
        self._attempt_responses: dict[str, ModelResponse] = {}
        self._attempt_validations: dict[str, dict[str, object]] = {}

    def _step_request_timeout(self, kind: str) -> float:
        if kind in {'CORRECTING','EXTRACTING_CHARACTERS','AUTHOR_EDIT'}:
            from ainovel.agents.correction_policy import CORRECTION_TIMEOUT_SECONDS
            return CORRECTION_TIMEOUT_SECONDS
        if kind == 'WRITING':
            return self._writer_request_timeout_seconds
        if kind == 'VALIDATING_CHAPTER':
            return self._coverage_request_timeout_seconds
        if kind == 'SUMMARIZING':
            return self._summary_request_timeout_seconds
        return self._request_timeout_seconds

    def advance(self, workflow_id: str) -> AdvanceResult:
        service = self._workflow_service()
        try:
            service.recover_expired_claims(workflow_id, self._clock.now())
            from ainovel.services.partial_approval import PartialApprovalService
            PartialApprovalService(service.session).handoff_remaining_review(workflow_id)
            claim = service.claim_step(
                workflow_id, EXECUTABLE_WORKFLOW_STATUSES, self._worker_id,
                writer_lease_seconds=max(300, int(self._writer_request_timeout_seconds) + 120),
                coverage_lease_seconds=max(300, int(self._coverage_request_timeout_seconds) + 120),
                summary_lease_seconds=max(300, int(self._summary_request_timeout_seconds) + 120),
            )
        finally:
            service.session.close()
        if claim is None:
            return self._current_result(workflow_id)
        if claim.kind == "CREATING_CANDIDATE_BATCH":
            return self._create_candidate_batch(claim)
        if claim.kind == 'SUMMARIZING':
            from ainovel.services.creation_first import can_finish_locally, finish_local_memory
            from ainovel.agents.memory_evidence import MemoryEvidenceError
            try:
                with self._session_factory() as session:
                    if can_finish_locally(session, claim):
                        finish_local_memory(session, claim, self._worker_id, self._clock.now())
                        return self._current_result(workflow_id)
            except (RequiredContextOverflow, MemoryEvidenceError) as error:
                from ainovel.services.scoped_context import MemoryContextBlocked
                if isinstance(error,MemoryEvidenceError):
                    error=MemoryContextBlocked(['章节或人物记忆依据需要核对，请到已完成章节审阅页修正后继续。'])
                with self._session_factory() as session:
                    WorkflowService(session,clock=self._clock).pause_context_overflow(
                        claim.id,self._worker_id,error,claim_revision=claim.revision)
                return self._current_result(workflow_id)
        if claim.kind == 'WRITING':
            from ainovel.services.creation_first import reuse_body
            with self._session_factory() as session:
                if reuse_body(session, claim, self._worker_id, self._clock.now()):
                    return self._current_result(workflow_id)
            from ainovel.services.revision_inheritance import reuse_unselected_chapter
            try:
                with self._session_factory() as session:
                    if reuse_unselected_chapter(session, claim, self._worker_id, self._clock.now()):
                        return self._current_result(workflow_id)
            except RequiredContextOverflow as error:
                with self._session_factory() as session:
                    WorkflowService(session, clock=self._clock).pause_context_overflow(
                        claim.id, self._worker_id, error, claim_revision=claim.revision)
                return self._current_result(workflow_id)
        budget_service = self._workflow_service()
        try:
            budget_workflow = budget_service.session.get(GenerationWorkflow,claim.workflow_id)
            try:
                budget_capabilities = self._provider(claim).capabilities(budget_workflow.model_name)
            except ProviderError as error:
                budget_service.pause_provider_failure(claim.id,self._worker_id,error,claim_revision=claim.revision)
                return self._current_result(workflow_id)
            except Exception:
                budget_service.pause_provider_failure(claim.id,self._worker_id,
                    ProviderUnavailable('provider is unavailable'),claim_revision=claim.revision)
                return self._current_result(workflow_id)
            if not budget_service.preflight_model_budget(
                claim.id, self._worker_id, claim_revision=claim.revision, capabilities=budget_capabilities
            ):
                self._stop_backfill(claim)
                return self._current_result(workflow_id)
        finally:
            budget_service.session.close()
        with self._session_factory() as session:
            workflow = session.get(GenerationWorkflow, claim.workflow_id)
            project_id = workflow.project_id
            is_v2_repair = (
                workflow is not None
                and workflow.generation_version == 2
                and claim.kind == "WRITING"
            )
            if is_v2_repair and not DraftRepairService(
                session
            ).reserve_repair_dispatch(
                claim.id, self._worker_id, claim_revision=claim.revision
            ):
                return self._current_result(workflow_id)

        try:
            request = self._build_request(claim)
        except RequiredContextOverflow as error:
            overflow_service = self._workflow_service()
            try:
                overflow_service.pause_context_overflow(
                    claim.id, self._worker_id, error, claim_revision=claim.revision
                )
            finally:
                overflow_service.session.close()
            self._stop_backfill(claim)
            return self._current_result(workflow_id)
        except ProviderError as error:
            provider_service = self._workflow_service()
            try:
                provider_service.pause_provider_failure(
                    claim.id, self._worker_id, error, claim_revision=claim.revision
                )
            finally:
                provider_service.session.close()
            self._stop_backfill(claim)
            return self._current_result(workflow_id)

        attempt_service = self._workflow_service()
        try:
            try:
                attempt = attempt_service.record_attempt_start(
                    claim.id, digest_request(request), claim_revision=claim.revision, request=request, capabilities=budget_capabilities
                )
            except ValueError:
                current = self._current_result(workflow_id)
                if current.status == "PAUSED_ATTEMPTS":
                    return current
                raise
        finally:
            attempt_service.session.close()
        try:
            if claim.kind in {'CORRECTING','REVIEWING'}:
                with self._session_factory() as session:
                    from ainovel.services.automatic_correction import AutomaticCorrectionService
                    AutomaticCorrectionService(session).reserve_attempt(claim.id,attempt.id)
            from ainovel.services.project_llm_guard import project_call
            with project_call(self._session_factory, project_id, attempt.id):
                run = self._runner.run_with_response(
                    self._provider(claim), request, self._result_type(claim)
                )
        except ProviderError as error:
            return self._record_failure(
                attempt.id, error, getattr(error, "response", None)
            )
        try:
            validations = self._validate_business_result(claim, run.result)
        except ProviderError as error:
            return self._record_failure(attempt.id, error, run.response)

        self._attempt_responses[attempt.id] = run.response
        self._attempt_validations[attempt.id] = validations
        try:
            return self._save_result_and_advance(attempt.id, claim, run.result)
        finally:
            self._attempt_responses.pop(attempt.id, None)
            self._attempt_validations.pop(attempt.id, None)

    def run_until_blocked(
        self, workflow_id: str, max_steps: int = 32
    ) -> AdvanceResult:
        if type(max_steps) is not int or max_steps <= 0:
            raise ValueError("max steps must be a positive integer")
        result = self._current_result(workflow_id)
        for _ in range(max_steps):
            if result.status not in EXECUTABLE_WORKFLOW_STATUSES:
                return result
            result = self.advance(workflow_id)
        return result

    def _workflow_service(self) -> WorkflowService:
        return WorkflowService(self._session_factory(), clock=self._clock)

    def _stop_backfill(self, step):
        if step.kind == 'EXTRACTING_CHARACTERS':
            from ainovel.services.character_backfill import CharacterBackfillService
            with self._session_factory() as session:
                CharacterBackfillService(session).fail(step.id)

    def _build_request(self, step: WorkflowStep) -> ModelRequest:
        if step.kind == 'AUTHOR_EDIT':
            from ainovel.services.author_edits import AuthorEditService
            with self._session_factory() as session:
                try:
                    return AuthorEditService(session).build_request(step,
                        self._provider(step).capabilities(session.get(GenerationWorkflow, step.workflow_id).model_name),
                        self._step_request_timeout(step.kind))
                except ValueError as error:
                    raise ProviderProtocolError(str(error)) from error
        from ainovel.services.creation_first import enabled, light_request
        if step.kind=='VALIDATING_CHAPTER':
            with self._session_factory() as session:
                if enabled(session,step.workflow_id):
                    return light_request(session,self,step)
        request = self._build_base_request(step)
        from ainovel.services.creation_first import adapt_request
        with self._session_factory() as session:
            from ainovel.services.review_notes import attach_notes
            return attach_notes(session, adapt_request(session, request, step), step)

    def _build_base_request(self, step: WorkflowStep) -> ModelRequest:
        self._ensure_summary_indexes(step.workflow_id)
        if step.kind == "REVIEWING":
            self._ensure_review_evidence(step.id)
        with self._session_factory() as session:
            persisted_step = session.get(WorkflowStep, step.id)
            if persisted_step is None:
                raise ValueError("workflow step not found")
            workflow = session.get(GenerationWorkflow, persisted_step.workflow_id)
            if workflow is None:
                raise ValueError("workflow not found")
            role = STEP_PROMPT_ROLES.get(persisted_step.kind)
            from ainovel.services.memory_first import MemoryFirstService, policy as memory_policy
            if persisted_step.kind == 'SUMMARIZING' and memory_policy(session,workflow.id):
                try:
                    return MemoryFirstService(session).build_request(workflow,persisted_step,
                        self._chapter_plan(session,workflow,persisted_step.ordinal),
                        self._provider(persisted_step).capabilities(workflow.model_name),
                        self._step_request_timeout(persisted_step.kind))
                except ValueError:
                    from ainovel.services.scoped_context import MemoryContextBlocked
                    raise MemoryContextBlocked(['章节或记忆来源已变化；请在已完成章节审阅页核对正文与状态变化后继续。']) from None
            from ainovel.services.scoped_context import ScopedContextService, MemoryContextBlocked, active_policy
            policy = active_policy(session, workflow.id)
            if policy is not None and policy.strategy == 'scoped_story_v1' and persisted_step.kind not in {'CORRECTING','EXTRACTING_CHARACTERS'}:
                scoped = ScopedContextService(session)
                try:
                    request = scoped.build_request(workflow.id, persisted_step.id,
                        capabilities=self._provider(persisted_step).capabilities(workflow.model_name),
                        timeout_seconds=self._step_request_timeout(persisted_step.kind))
                except RequiredContextOverflow:
                    raise
                except ValueError:
                    raise MemoryContextBlocked(['memory source validation failed / 记忆来源校验失败，请查看输入预览']) from None
                scoped.save_packet(request)
                session.commit()
                return request
            if role is None:
                raise ValueError("workflow step does not use a model")
            snapshot = next(
                (
                    item
                    for item in self._prompt_service_factory(session).list_snapshots(
                        workflow.id
                    )
                    if item.role == role
                ),
                None,
            )
            if snapshot is None:
                raise ValueError("workflow prompt snapshot not found")
            if persisted_step.kind == 'SUMMARIZING':
                from ainovel.services.character_memory import character_snapshot
                snapshot = character_snapshot(session, workflow.id) or snapshot
            payload = self._task_payload(session, workflow, persisted_step)
            from ainovel.services.stages import StageService

            stage_context = None if persisted_step.kind in {'CORRECTING','EXTRACTING_CHARACTERS'} else StageService(session).workflow_context(
                workflow.id, persisted_step.ordinal,
                include_roadmap=persisted_step.kind == "PLANNING",
                scoped_memory=bool(memory_policy(session,workflow.id)),
            )
            scoped_outline_keys = set()
            if stage_context is not None:
                scoped_outline_keys = set(stage_context.pop("_scoped_outline_keys", []))
                payload["stage"] = stage_context
                if scoped_outline_keys and "official_outline_tree" in payload:
                    payload["official_outline_tree"] = [node for node in payload["official_outline_tree"]
                                                        if node["stable_key"] not in scoped_outline_keys]
            configured_input = self._positive_snapshot_parameter(
                snapshot, "max_input_tokens"
            )
            configured_output = self._positive_snapshot_parameter(
                snapshot, "max_output_tokens"
            )
            if persisted_step.kind == 'CORRECTING' and not snapshot.parameters.get('output_capacity_v1'):
                from ainovel.agents.correction_policy import CORRECTION_OUTPUT_TOKENS
                configured_output = CORRECTION_OUTPUT_TOKENS
            provider = self._provider(persisted_step)
            try:
                capabilities = provider.capabilities(workflow.model_name)
                from ainovel.services.output_capacity import step_output
                output_tokens = step_output(session, workflow, persisted_step,
                    min(configured_output, WorkflowService(session)._configured_step_token_budget(workflow,persisted_step)[1]),
                    model_limit=capabilities.max_output_tokens)
            except ProviderError:
                raise
            except Exception:
                raise ProviderUnavailable("provider is unavailable") from None
            try:
                input_capacity = effective_input_capacity(
                    configured_input,
                    capabilities.context_window,
                    output_tokens,
                )
            except ValueError:
                raise RequiredContextOverflow(
                    "provider_capacity", configured_input, 0
                ) from None

            uses_context = persisted_step.kind not in {"SUMMARIZING", "CORRECTING", "EXTRACTING_CHARACTERS"}
            if uses_context:
                payload["context_packet"] = {
                    "packet_id": "0" * 36,
                    "items": [],
                }
            provisional = self._request(
                workflow,
                persisted_step,
                snapshot,
                payload,
                input_capacity,
                output_tokens,
            )
            context_service = self._context_service_factory(session)
            estimator = context_service.budgeter.estimator
            fixed_overhead = estimator.estimate(_canonical_json(asdict(provisional)))
            if fixed_overhead > input_capacity:
                session.rollback()
                raise RequiredContextOverflow(
                    "request_framing", fixed_overhead, input_capacity
                )

            if not uses_context:
                session.rollback()
                return provisional
            ContextIndexService(session).rebuild_official(workflow.project_id)
            candidates = ContextBuilder(session).candidates_for_step(
                workflow.id, persisted_step.id
            )
            provided = {item['summary_artifact_id'] for item in payload.get('previous_official_summaries', [])}
            if provided:
                candidates = [c for c in candidates if not (
                    c.source_type in ('chapter_summary','chapter_summary_delta','event_chain') and c.stable_key.split(':',1)[-1] in provided)]
            if scoped_outline_keys:
                # The frozen stage node already carries the applicable hint.
                # Do not reintroduce it as global context for later chapters.
                scoped_sources = {f"{workflow.base_outline_version_id}:{key}" for key in scoped_outline_keys}
                candidates = [candidate for candidate in candidates
                              if not (candidate.state_scope == "official"
                                      and candidate.stable_key.partition(":")[2] in scoped_sources)]
            packet = context_service.build_packet(
                workflow.id,
                persisted_step.id,
                [candidate for candidate in candidates if candidate.required],
                [candidate for candidate in candidates if not candidate.required],
                {
                    "input_capacity_tokens": input_capacity,
                    "reserved_output_tokens": output_tokens,
                    "fixed_overhead_tokens": fixed_overhead,
                },
            )
            request = replace(provisional, input_payload={
                **provisional.input_payload,
                "context_packet": self._packet_payload(session, packet.id),
            })
            request = self._trim_to_serialized_capacity(
                session, packet, request, estimator, input_capacity
            )
            session.rollback()
            return request

    def _provider(self, step: WorkflowStep) -> ModelProvider:
        with self._session_factory() as session:
            workflow = session.get(GenerationWorkflow, step.workflow_id)
            if workflow is None:
                raise ValueError("workflow not found")
            key = (workflow.id, workflow.provider_name, workflow.model_name)
            provider = self._providers.get(key)
            if provider is None:
                provider = self._provider_resolver.resolve(
                    workflow.provider_name, workflow.model_name,
                    model_profile_version_id=workflow.model_profile_version_id,
                )
                self._providers[key] = provider
            session.rollback()
            return provider

    def _result_type(self, step: WorkflowStep) -> type[BaseModel]:
        if step.kind=='AUTHOR_EDIT':
            from ainovel.services.author_edits import proposal_schema
            with self._session_factory() as session:
                return proposal_schema(session,step.id)
        if step.kind=='EXTRACTING_CHARACTERS':
            from ainovel.agents.correction_contracts import CharacterExtraction
            return CharacterExtraction
        if step.kind=='CORRECTING':
            from ainovel.agents.correction_contracts import CorrectionProposal
            return CorrectionProposal
        from ainovel.services.workflows import planning_schema_for_workflow
        with self._session_factory() as session:
            workflow = session.get(GenerationWorkflow, step.workflow_id)
            if workflow is None:
                raise ValueError("workflow not found")
            result_type = (
                V2_AGENT_SCHEMAS.get(STEP_PROMPT_ROLES.get(step.kind, ""))
                if workflow.generation_version == 2
                else _RESULT_BY_STEP.get(step.kind)
            )
            if step.kind == 'PLANNING':
                result_type = planning_schema_for_workflow(session, workflow.id)
            from ainovel.services.creation_first import enabled
            if enabled(session, workflow.id):
                from ainovel.agents.creation_first import CreativeDraft, LightReview
                result_type = {'WRITING': CreativeDraft, 'VALIDATING_CHAPTER': LightReview}.get(step.kind, result_type)
            if step.kind == 'SUMMARIZING':
                from ainovel.services.character_memory import character_snapshot
                if character_snapshot(session,workflow.id):
                    from ainovel.agents.correction_contracts import ChapterSummaryWithCharacters
                    result_type=ChapterSummaryWithCharacters
                from ainovel.services.memory_first import policy as memory_policy
                if memory_policy(session,workflow.id):
                    from ainovel.agents.memory_first import MemoryPatch
                    result_type=MemoryPatch
            session.rollback()
        if result_type is None:
            raise ValueError("workflow step does not have a result schema")
        return result_type

    def _record_failure(
        self,
        attempt_id: str,
        error: ProviderError,
        response: ModelResponse | None = None,
    ) -> AdvanceResult:
        service = self._workflow_service()
        try:
            workflow = service.fail_attempt(attempt_id, error, response=response)
            workflow_id = workflow.id
            from ainovel.models import ModelAttempt
            from ainovel.services.automatic_correction import AutomaticCorrectionService
            attempt=service.session.get(ModelAttempt,attempt_id)
            AutomaticCorrectionService(service.session).fail(attempt.step_id)
            from ainovel.services.character_backfill import CharacterBackfillService
            CharacterBackfillService(service.session).fail(attempt.step_id)
        finally:
            service.session.close()
        return self._current_result(workflow_id)

    def _save_result_and_advance(
        self, attempt_id: str, step: WorkflowStep, result: BaseModel
    ) -> AdvanceResult:
        response = self._attempt_responses.get(attempt_id)
        if response is None:
            raise ValueError("model response metadata is unavailable")
        finalize_step = not (
            step.kind == "REVIEWING"
            and isinstance(result, BatchReview)
            and result.passed is False
            and bool(result.evidence_queries)
        )
        generation_version = self._generation_version(step.workflow_id)
        if step.kind=='REVIEWING':
            with self._session_factory() as session:
                from ainovel.services.automatic_correction import AutomaticCorrectionService
                if AutomaticCorrectionService(session).for_step(step.id):
                    finalize_step=True
        if (
            generation_version == 2
            and step.kind == "WRITING"
            and isinstance(result, WorkChapterDraft)
            and count_visible_characters(result.body) < 4500
        ):
            finalize_step = False
        service = self._workflow_service()
        try:
            from ainovel.services.character_memory import CharacterEvidenceError
            from ainovel.agents.memory_first import MemoryPatch
            from ainovel.services.memory_first import MemoryFirstService, MemoryEvidenceError
            try:
                if isinstance(result,MemoryPatch):
                    try:
                        result=MemoryFirstService(service.session).materialize(step.workflow_id,step.ordinal,result)
                    except MemoryEvidenceError:
                        raise
                    except ValueError as error:
                        raise MemoryEvidenceError('patch_invalid') from error
                artifact = service.complete_attempt(
                    attempt_id, response, result, finalize_step=finalize_step
                )
            except StaleOutlineCompletion:
                self._stop_backfill(step)
                return self._current_result(step.workflow_id)
            except CharacterEvidenceError:
                return self._record_failure(attempt_id,
                    ResponseFailure(FailureReason.CHARACTER_EVIDENCE), response)
            except MemoryEvidenceError as error:
                failure=ResponseFailure(FailureReason.MEMORY_EVIDENCE)
                failure.memory_issue=error.issue
                return self._record_failure(attempt_id,failure,response)
            except ValueError:
                if step.kind != 'AUTHOR_EDIT':
                    raise
                service.session.rollback()
                return self._record_failure(attempt_id, ProviderProtocolError(
                    '局部修改未通过校验：原文定位、修改范围、字数或来源版本不符。正文未改变；请调整意见后再提交。'), response)
        finally:
            service.session.close()

        if artifact is None:
            return self._current_result(step.workflow_id)

        if step.kind in {'CORRECTING','REVIEWING'}:
            with self._session_factory() as session:
                from ainovel.services.automatic_correction import AutomaticCorrectionService
                AutomaticCorrectionService(session).after_completion(step.id,attempt_id)

        if step.kind == "WRITING" and generation_version == 1:
            self._persist_validation_artifact(
                artifact.id, self._attempt_validations.get(attempt_id, {})
            )
        elif step.kind == "SUMMARIZING":
            with self._session_factory() as session:
                ContextIndexService(session).index_workflow_artifact(artifact.id)
        elif step.kind == "REVIEWING" and not finalize_step:
            self._ensure_review_evidence(step.id)

        if step.kind == 'REVIEWING' and finalize_step:
            with self._session_factory() as session:
                from ainovel.services.automatic_correction import AutomaticCorrectionService
                AutomaticCorrectionService(session).maybe_start_automatic(step.workflow_id)

        current = self._current_result(step.workflow_id)
        return AdvanceResult(
            workflow_id=current.workflow_id,
            status=current.status,
            completed_step=step.kind if finalize_step else None,
            waiting_for=current.waiting_for,
            candidate_batch_id=current.candidate_batch_id,
        )

    def _current_result(self, workflow_id: str) -> AdvanceResult:
        with self._session_factory() as session:
            workflow = session.get(GenerationWorkflow, workflow_id)
            if workflow is None:
                raise ValueError("workflow not found")
            result = AdvanceResult(
                workflow_id=workflow.id,
                status=workflow.status,
                completed_step=None,
                waiting_for=_WAITING_FOR.get(workflow.status),
                candidate_batch_id=workflow.candidate_batch_id,
            )
            session.rollback()
            return result

    @classmethod
    def _task_payload(
        self,
        session: Session,
        workflow: GenerationWorkflow,
        step: WorkflowStep,
        *, readonly: bool = False, scoped_packet: bool = False,
    ) -> dict[str, object]:
        from ainovel.services.revision_context import build_revision_input
        payload = self._base_task_payload(session, workflow, step, readonly=readonly, scoped_packet=scoped_packet)
        revision = build_revision_input(session, workflow.id, STEP_PROMPT_ROLES.get(step.kind), step.ordinal)
        if revision is not None:
            payload['author_revision'] = revision
        if step.kind == 'WRITING':
            from ainovel.models import AuditEvent
            event=session.scalar(select(AuditEvent).where(AuditEvent.entity_id==workflow.id,
                AuditEvent.action=='partial_revision_prepared').order_by(AuditEvent.created_at.desc(),AuditEvent.id.desc()))
            if event and step.ordinal >= event.details['from_ordinal']:
                payload['author_revision']={'feedback':event.details['feedback'],
                    'instruction':'按作者意见修订未批准章节，保持已批准前缀与计划不变；后续章节须适配修订后的连续性。'}
        return payload

    @classmethod
    def _base_task_payload(self, session, workflow, step, *, readonly=False, scoped_packet=False):
        if step.kind=='EXTRACTING_CHARACTERS':
            from ainovel.services.character_backfill import CharacterBackfillService
            try:
                return CharacterBackfillService(session).request_payload(step.id)
            except ValueError as error:
                raise ProviderProtocolError('character extraction source or authorization changed') from error
        if step.kind=='CORRECTING':
            from ainovel.services.automatic_correction import AutomaticCorrectionService
            return AutomaticCorrectionService(session).proposal_input(step.id)
        if step.kind == "PLANNING":
            project = session.get(NovelProject, workflow.project_id)
            constitution = (
                session.get(
                    ConstitutionVersion, project.current_constitution_version_id
                )
                if project is not None
                and project.current_constitution_version_id is not None
                else None
            )
            if project is None or constitution is None or not constitution.author_approved:
                raise ValueError("workflow project constitution is invalid")
            chapter_count, visible_count = session.execute(
                select(
                    func.count(Chapter.id),
                    func.coalesce(func.sum(Chapter.visible_char_count), 0),
                ).where(
                    Chapter.project_id == workflow.project_id,
                    Chapter.official_chapter_number.is_not(None),
                )
            ).one()
            payload = {
                "official_outline_id": workflow.base_outline_version_id,
                "requested_chapters": workflow.requested_chapters,
                "official_chapter_statistics": {
                    "chapter_count": chapter_count,
                    "visible_character_count": visible_count,
                },
                "budgets": self._budget_payload(workflow),
            }
            if not scoped_packet:
                outline_nodes = session.scalars(select(OutlineNode)
                    .where(OutlineNode.outline_version_id == workflow.base_outline_version_id)
                    .order_by(OutlineNode.order, OutlineNode.stable_key)).all()
                payload["project_constitution"] = deepcopy(constitution.content)
                payload["official_outline_tree"] = [
                    {
                        "stable_key": node.stable_key,
                        "parent_key": node.parent_key,
                        "kind": node.kind,
                        "title": node.title,
                        "order": node.order,
                        "payload": deepcopy(node.payload),
                        "author_locked": node.author_locked,
                    }
                    for node in outline_nodes
                ]
            return payload
        if step.kind == "WRITING":
            from ainovel.agents.writing_requirements import length_requirement
            chapter_plan = self._chapter_plan(session, workflow, step.ordinal)
            payload = {
                "length_requirement": length_requirement(),
                "ordinal": step.ordinal,
                "chapter_plan": chapter_plan,
            }
            if not scoped_packet:
                payload["previous_candidate_summaries"] = self._prior_summaries(session, workflow, step.ordinal)
            from ainovel.services.memory_first import MemoryFirstService, policy as memory_policy
            if memory_policy(session,workflow.id):
                memory=MemoryFirstService(session)
                query=_canonical_json(chapter_plan)
                payload['active_memory'],payload['candidate_state']=memory.context_state(workflow,step.ordinal,query)
            from ainovel.services.partial_approval import approved_through
            submitted = 0 if scoped_packet else approved_through(session, workflow.id)
            if submitted:
                records=ContextIndexService(session)._official_memory_records(workflow.project_id)
                validated={r['source_id'] for r in records if r['source_type']=='chapter_summary'}
                formal=[]
                for item in payload['previous_candidate_summaries']:
                    if item['ordinal']<=submitted:
                        artifact=self._active_artifact_for_ordinal(session,workflow.id,'chapter_summary_delta',item['ordinal'])
                        if artifact.id not in validated:
                            raise ValueError('approved summary provenance missing')
                        formal.append({**item,'approved':True,'summary_artifact_id':artifact.id})
                payload['previous_candidate_summaries']=[i for i in payload['previous_candidate_summaries'] if i['ordinal']>submitted]
                payload['previous_official_summaries']=formal
            if workflow.generation_version == 2:
                state = DraftRepairService(session).get_for_writing_step(step.id)
                if state is not None:
                    payload["repair"] = repair_payload(state)
            from ainovel.services.character_memory import CharacterMemoryService
            people=CharacterMemoryService(session).candidates(workflow.id,step.ordinal)
            if people:
                payload['candidate_characters']=people
            return payload
        if step.kind == "VALIDATING_CHAPTER":
            state = session.scalar(
                select(ChapterDraftRepair)
                .join(WorkflowStep, WorkflowStep.id == ChapterDraftRepair.writing_step_id)
                .where(
                    ChapterDraftRepair.workflow_id == workflow.id,
                    WorkflowStep.ordinal == step.ordinal,
                )
            )
            if state is None:
                raise ValueError("coverage validation requires an accepted work draft")
            return {
                "ordinal": step.ordinal,
                "chapter_plan": self._chapter_plan(session, workflow, step.ordinal),
                "draft": deepcopy(state.latest_payload),
            }
        if step.kind == "SUMMARIZING":
            from ainovel.services.memory_first import MemoryFirstService, policy as memory_policy
            if memory_policy(session,workflow.id):
                return MemoryFirstService(session).request_payload(workflow,step,self._chapter_plan(session,workflow,step.ordinal))
            chapter = self._active_artifact_for_ordinal(
                session, workflow.id, "chapter_draft", step.ordinal
            )
            if chapter is None:
                raise ValueError("summarizer requires the generated chapter")
            payload = {
                "chapter": deepcopy(chapter.payload),
                "chapter_plan": self._chapter_plan(
                    session, workflow, step.ordinal
                ),
            }
            from ainovel.services.character_memory import character_snapshot
            if character_snapshot(session, workflow.id):
                payload["body_source"] = {"source_id":chapter.id,"source_version":chapter.content_hash,
                    "content_hash":chapter.content_hash,"field_path":"/body"}
            return payload
        if step.kind == "REVIEWING":
            payload=self._reviewer_payload(session, workflow, step, readonly=readonly)
            from ainovel.services.writing_maintenance import maintenance_enabled
            if maintenance_enabled(session,workflow.id):
                from ainovel.services.character_review import review_character_context
                payload['character_consistency']=review_character_context(session,workflow,payload)
            return payload
        raise ValueError("workflow step does not use a task payload")

    def _request(
        self,
        workflow: GenerationWorkflow,
        step: WorkflowStep,
        snapshot: WorkflowPromptSnapshot,
        payload: dict[str, object],
        input_capacity: int,
        output_tokens: int,
    ) -> ModelRequest:
        system_prompt, output_schema = workflow_prompt(
            snapshot.prompt_body, deepcopy(snapshot.output_schema), step.kind, payload,
        )
        return ModelRequest(
            model=workflow.model_name,
            system_prompt=system_prompt,
            input_payload=deepcopy(payload),
            output_schema=output_schema,
            max_input_tokens=input_capacity,
            max_output_tokens=output_tokens,
            timeout_seconds=self._step_request_timeout(step.kind),
            metadata={
                "agent_role": STEP_PROMPT_ROLES[step.kind],
                "schema_name": STEP_RESULT_KINDS[step.kind],
                "workflow_id": workflow.id,
                "step_id": step.id,
                "attempt": str(step.attempt_count + 1),
                "round": str(step.position),
                "ordinal": "" if step.ordinal is None else str(step.ordinal),
                "generation_version": str(workflow.generation_version),
            },
        )

    @staticmethod
    def _positive_snapshot_parameter(
        snapshot: WorkflowPromptSnapshot, name: str
    ) -> int:
        value = snapshot.parameters.get(name)
        if type(value) is not int or value <= 0:
            raise ValueError("workflow prompt snapshot token limit is invalid")
        return value

    @staticmethod
    def _budget_payload(workflow: GenerationWorkflow) -> dict[str, int]:
        return {
            "planner_input": workflow.planner_input_tokens,
            "planner_output": workflow.planner_output_tokens,
            "writer_input": workflow.writer_input_tokens,
            "writer_output": workflow.writer_output_tokens,
            "summarizer_input": workflow.summarizer_input_tokens,
            "summarizer_output": workflow.summarizer_output_tokens,
            "reviewer_input": workflow.reviewer_input_tokens,
            "reviewer_output": workflow.reviewer_output_tokens,
        }

    @staticmethod
    def _plan_artifact(
        session: Session, workflow_id: str
    ) -> WorkflowArtifact:
        artifact = session.scalar(
            select(WorkflowArtifact)
            .join(
                WorkflowStep,
                WorkflowStep.active_artifact_id == WorkflowArtifact.id,
            )
            .where(
                WorkflowArtifact.workflow_id == workflow_id,
                WorkflowArtifact.kind == "batch_plan",
                WorkflowStep.kind == "PLANNING",
                WorkflowStep.status == "COMPLETED",
            )
        )
        if artifact is None:
            raise ValueError("approved batch plan is unavailable")
        decision = session.scalar(
            select(PlanDecision.id).where(
                PlanDecision.workflow_id == workflow_id,
                PlanDecision.decision == "approved",
            )
        )
        if decision is None:
            from ainovel.services.revision_inheritance import approved_plan_evidence
            if not approved_plan_evidence(session, workflow_id, artifact):
                raise ValueError("batch plan has not been approved")
        return artifact

    @classmethod
    def _chapter_plan(
        self,
        session: Session,
        workflow: GenerationWorkflow,
        ordinal: int | None,
    ) -> dict[str, object]:
        if ordinal is None:
            raise ValueError("chapter ordinal is required")
        plan = self._plan_artifact(session, workflow.id)
        for chapter in plan.payload.get("chapters", []):
            if isinstance(chapter, dict) and chapter.get("ordinal") == ordinal:
                return deepcopy(chapter)
        raise ValueError("approved chapter plan is unavailable")

    @staticmethod
    def _active_artifact_for_ordinal(
        session: Session,
        workflow_id: str,
        kind: str,
        ordinal: int | None,
    ) -> WorkflowArtifact | None:
        return session.scalar(
            select(WorkflowArtifact)
            .join(
                WorkflowStep,
                WorkflowStep.active_artifact_id == WorkflowArtifact.id,
            )
            .where(
                WorkflowArtifact.workflow_id == workflow_id,
                WorkflowArtifact.kind == kind,
                WorkflowArtifact.ordinal == ordinal,
                WorkflowStep.status == "COMPLETED",
            )
        )

    @classmethod
    def _prior_summaries(
        self,
        session: Session,
        workflow: GenerationWorkflow,
        ordinal: int | None,
    ) -> list[dict[str, object]]:
        if ordinal is None:
            raise ValueError("writer ordinal is required")
        rows = session.scalars(
            select(WorkflowArtifact)
            .join(
                WorkflowStep,
                WorkflowStep.active_artifact_id == WorkflowArtifact.id,
            )
            .where(
                WorkflowArtifact.workflow_id == workflow.id,
                WorkflowArtifact.kind == "chapter_summary_delta",
                WorkflowArtifact.ordinal.is_not(None),
                WorkflowArtifact.ordinal < ordinal,
                WorkflowStep.status == "COMPLETED",
            )
            .order_by(WorkflowArtifact.ordinal)
        ).all()
        if len(rows) != ordinal - 1:
            raise ValueError("writer requires every previous candidate summary")
        from ainovel.services.memory_first import policy as memory_policy
        if memory_policy(session,workflow.id):
            from ainovel.agents.memory_first import short_digest
            return [{'ordinal':row.ordinal,'summary':short_digest(row.payload['summary'])} for row in rows[-2:]]
        return [
            {
                "ordinal": row.ordinal,
                "summary": row.payload["summary"],
                "state_delta": deepcopy(row.payload["state_delta"]),
            }
            for row in rows
        ]

    @classmethod
    def _reviewer_payload(
        self,
        session: Session,
        workflow: GenerationWorkflow,
        step: WorkflowStep,
        *, readonly: bool = False,
    ) -> dict[str, object]:
        from ainovel.services.partial_approval import active_segment, PartialApprovalService
        segment = active_segment(session, workflow.id)
        if segment and segment.artifact_manifest.get("review_step_id") == step.id:
            return PartialApprovalService(session).review_input(segment.id)
        plan = self._plan_artifact(session, workflow.id)
        reports: list[dict[str, object]] = []
        for ordinal in range(1, workflow.requested_chapters + 1):
            chapter = self._active_artifact_for_ordinal(
                session, workflow.id, "chapter_draft", ordinal
            )
            summary = self._active_artifact_for_ordinal(
                session, workflow.id, "chapter_summary_delta", ordinal
            )
            if chapter is None or summary is None:
                raise ValueError("reviewer requires completed chapter reports")
            validation = self._validation_payload(session, chapter, readonly=readonly)
            reports.append(
                {
                    "ordinal": ordinal,
                    "title": chapter.payload["title"],
                    "summary": summary.payload["summary"],
                    "state_delta": deepcopy(summary.payload["state_delta"]),
                    "visible_char_count": chapter.visible_char_count,
                    "validation_results": validation,
                }
            )
        return {
            "approved_batch_plan": deepcopy(plan.payload),
            "chapter_reports": reports,
            "evidence": self._review_evidence_payload(session, workflow, step),
        }

    @staticmethod
    def _review_evidence_payload(session, workflow, step):
        evidence_rows = session.scalars(
            select(WorkflowArtifact)
            .where(
                WorkflowArtifact.workflow_id == workflow.id,
                WorkflowArtifact.step_id == step.id,
                WorkflowArtifact.kind == "review_evidence_excerpt",
            )
            .order_by(WorkflowArtifact.created_at, WorkflowArtifact.id)
        ).all()
        for artifact in evidence_rows:
            ContextIndexService(session)._canonical_excerpt_text(artifact, workflow)
        return [
                {
                    "query": artifact.payload["query"],
                    "canonical_source_type": artifact.payload[
                        "canonical_source_type"
                    ],
                    "canonical_source_id": artifact.payload[
                        "canonical_source_id"
                    ],
                    "excerpt_start": artifact.payload["excerpt_start"],
                    "excerpt_end": artifact.payload["excerpt_end"],
                    "text": artifact.text_content,
                }
                for artifact in evidence_rows
            ]

    @staticmethod
    def _packet_payload(session: Session, packet_id: str) -> dict[str, object]:
        items = session.scalars(
            select(ContextPacketItem)
            .where(
                ContextPacketItem.packet_id == packet_id,
                ContextPacketItem.selected.is_(True),
            )
            .order_by(ContextPacketItem.position)
        ).all()
        return {
            "packet_id": packet_id,
            "items": [
                {
                    "stable_key": item.stable_source_key,
                    "layer": item.layer,
                    "source_type": item.source_type,
                    "source_version": item.source_version,
                    "state_scope": item.state_scope,
                    "text": item.text_snapshot,
                    "excerpt_start": item.excerpt_start,
                    "excerpt_end": item.excerpt_end,
                }
                for item in items
            ],
        }

    def _trim_to_serialized_capacity(
        self,
        session: Session,
        packet: ContextPacket,
        request: ModelRequest,
        estimator: Any,
        input_capacity: int,
    ) -> ModelRequest:
        current = request
        while estimator.estimate(_canonical_json(asdict(current))) > input_capacity:
            removable = session.scalar(
                select(ContextPacketItem)
                .where(
                    ContextPacketItem.packet_id == packet.id,
                    ContextPacketItem.selected.is_(True),
                    ContextPacketItem.required.is_(False),
                )
                .order_by(
                    ContextPacketItem.layer.desc(),
                    ContextPacketItem.relevance,
                    ContextPacketItem.temporal_distance.desc(),
                    ContextPacketItem.stable_source_key.desc(),
                )
            )
            if removable is None:
                used = estimator.estimate(_canonical_json(asdict(current)))
                session.rollback()
                raise RequiredContextOverflow(
                    "serialized_request", used, input_capacity
                )
            session.execute(
                update(ContextPacketItem)
                .where(
                    ContextPacketItem.id == removable.id,
                    ContextPacketItem.selected.is_(True),
                    ContextPacketItem.required.is_(False),
                )
                .values(selected=False, trim_reason="serialized_budget")
            )
            session.execute(
                update(ContextPacket)
                .where(ContextPacket.id == packet.id)
                .values(
                    used_input_tokens=ContextPacket.used_input_tokens
                    - removable.estimated_tokens
                )
            )
            session.commit()
            current = replace(current, input_payload={
                **current.input_payload,
                "context_packet": self._packet_payload(session, packet.id),
            })
        return current

    def _validate_business_result(
        self, step: WorkflowStep, result: BaseModel
    ) -> dict[str, object]:
        with self._session_factory() as session:
            workflow = session.get(GenerationWorkflow, step.workflow_id)
            if workflow is None:
                raise ValueError("workflow not found")
            generation_version = workflow.generation_version
            session.rollback()
        if step.kind == "PLANNING":
            expected_plan = self._result_type(step)
            if not isinstance(result, expected_plan):
                raise ResponseFailure(FailureReason.PLAN)
            with self._session_factory() as session:
                workflow = session.get(GenerationWorkflow, step.workflow_id)
                if workflow is None or len(result.chapters) != workflow.requested_chapters:
                    raise ResponseFailure(FailureReason.PLAN)
                from ainovel.services.workflows import validate_stage_plan
                try:
                    validate_stage_plan(session, workflow.id, result.model_dump())
                except ValueError:
                    raise ResponseFailure(FailureReason.PLAN) from None
                session.rollback()
            return {}
        if step.kind == "VALIDATING_CHAPTER":
            if not isinstance(result, ChapterCoverage):
                raise ResponseFailure(FailureReason.PLAN)
            return {}
        if step.kind != "WRITING":
            return {}
        expected_draft = WorkChapterDraft if generation_version == 2 else ChapterDraft
        if not isinstance(result, expected_draft) or step.ordinal is None:
            raise ResponseFailure(FailureReason.PLAN)
        with self._session_factory() as session:
            workflow = session.get(GenerationWorkflow, step.workflow_id)
            if workflow is None:
                raise ValueError("workflow not found")
            validations = self._chapter_validation_results(
                session,
                workflow,
                step.ordinal,
                result.title,
                result.body,
            )
            session.rollback()
        if not validations['nonblank_title'] or not validations['nonblank_body']:
            raise ResponseFailure(FailureReason.CHAPTER_EMPTY)
        if not validations['visible_length_valid'] and not (
            generation_version == 2
            and validations['visible_character_count'] < 4500
        ):
            count = validations['visible_character_count']
            reason = FailureReason.TOO_SHORT if count < 4500 else FailureReason.TOO_LONG
            raise ResponseFailure(reason, visible_count=count)
        required_checks = [
            ('approved_plan_ordinal', FailureReason.PLAN),
            ('ordinal_continuity', FailureReason.ORDINAL),
        ]
        if generation_version == 1:
            required_checks.extend(
                [
                    ('approved_goal_present', FailureReason.GOAL),
                    ('approved_key_event_present', FailureReason.HOOK),
                ]
            )
        for key, reason in required_checks:
            if not validations[key]:
                raise ResponseFailure(reason)
        if validations['obvious_repeated_blocks']:
            raise ResponseFailure(FailureReason.REPEATED)
        return validations

    @classmethod
    def _chapter_validation_results(
        self,
        session: Session,
        workflow: GenerationWorkflow,
        ordinal: int,
        title: str,
        body: str,
    ) -> dict[str, object]:
        from ainovel.services.workflows import planning_schema_for_workflow
        from ainovel.agents.contracts import PlotPointBatchPlanDraft, PlotPointChapterPlan
        plan_type = (PlotPointChapterPlan if planning_schema_for_workflow(session, workflow.id) is PlotPointBatchPlanDraft
                     else ChapterPlanV2 if workflow.generation_version == 2 else ChapterPlan)
        chapter_plan = plan_type.model_validate(
            self._chapter_plan(session, workflow, ordinal)
        )
        completed_writers = session.scalar(
            select(func.count())
            .select_from(WorkflowStep)
            .where(
                WorkflowStep.workflow_id == workflow.id,
                WorkflowStep.kind == "WRITING",
                WorkflowStep.ordinal < ordinal,
                WorkflowStep.status == "COMPLETED",
                WorkflowStep.active_artifact_id.is_not(None),
            )
        )
        paragraphs = [
            paragraph.strip()
            for paragraph in re.split(r"\n\s*\n", body)
            if len(paragraph.strip()) >= 80
        ]
        normalized_body = self._coverage_text(body)
        visible_count = count_visible_characters(body)
        return {
            "nonblank_title": bool(title.strip()),
            "nonblank_body": bool(body.strip()),
            "visible_character_count": visible_count,
            "visible_length_valid": 4500 <= visible_count <= 6000,
            "approved_plan_ordinal": chapter_plan.ordinal == ordinal,
            "approved_goal_present": self._coverage_text(chapter_plan.goal)
            in normalized_body,
            "approved_key_event_present": self._coverage_text(
                chapter_plan.ending_hook
            )
            in normalized_body,
            "obvious_repeated_blocks": len(paragraphs) != len(set(paragraphs)),
            "ordinal_continuity": completed_writers == ordinal - 1,
        }

    @staticmethod
    def _coverage_text(value: str) -> str:
        return re.sub(r"\s+", "", value).casefold()

    def _generation_version(self, workflow_id: str) -> int:
        with self._session_factory() as session:
            version = session.scalar(
                select(GenerationWorkflow.generation_version).where(
                    GenerationWorkflow.id == workflow_id
                )
            )
            session.rollback()
        if version is None:
            raise ValueError("workflow not found")
        return version

    def _persist_validation_artifact(
        self, chapter_artifact_id: str, validations: dict[str, object]
    ) -> None:
        with self._session_factory() as session:
            chapter = session.get(WorkflowArtifact, chapter_artifact_id)
            if chapter is None:
                raise ValueError("chapter artifact not found")
            existing = session.scalar(
                select(WorkflowArtifact).where(
                    WorkflowArtifact.workflow_id == chapter.workflow_id,
                    WorkflowArtifact.step_id == chapter.step_id,
                    WorkflowArtifact.kind == "chapter_validation",
                    WorkflowArtifact.ordinal == chapter.ordinal,
                )
            )
            if existing is not None:
                session.rollback()
                return
            payload = deepcopy(validations)
            canonical = _canonical_json(payload)
            session.add(
                WorkflowArtifact(
                    id=str(uuid4()),
                    workflow_id=chapter.workflow_id,
                    step_id=chapter.step_id,
                    kind="chapter_validation",
                    ordinal=chapter.ordinal,
                    text_content=None,
                    payload=payload,
                    visible_char_count=chapter.visible_char_count,
                    content_hash=sha256(canonical.encode("utf-8")).hexdigest(),
                )
            )
            session.commit()

    @classmethod
    def _validation_payload(
        self, session: Session, chapter: WorkflowArtifact, *, readonly: bool = False
    ) -> dict[str, object]:
        row = session.scalar(
            select(WorkflowArtifact).where(
                WorkflowArtifact.workflow_id == chapter.workflow_id,
                WorkflowArtifact.step_id == chapter.step_id,
                WorkflowArtifact.kind == "chapter_validation",
                WorkflowArtifact.ordinal == chapter.ordinal,
            )
        )
        if row is None:
            workflow = session.get(GenerationWorkflow, chapter.workflow_id)
            if workflow is None or chapter.ordinal is None:
                raise ValueError("chapter validation context is unavailable")
            payload = self._chapter_validation_results(
                session,
                workflow,
                chapter.ordinal,
                chapter.payload["title"],
                chapter.payload["body"],
            )
            if workflow.generation_version == 2:
                coverage_step = session.get(WorkflowStep, chapter.step_id)
                coverage = session.scalar(
                    select(WorkflowArtifact).where(
                        WorkflowArtifact.workflow_id == chapter.workflow_id,
                        WorkflowArtifact.step_id == chapter.step_id,
                        WorkflowArtifact.kind == "chapter_coverage",
                        WorkflowArtifact.ordinal == chapter.ordinal,
                    )
                )
                if coverage_step is None or coverage is None:
                    raise ValueError("chapter coverage evidence is unavailable")
                payload.pop("approved_goal_present", None)
                payload.pop("approved_key_event_present", None)
                payload["coverage"] = deepcopy(coverage.payload)
                payload["coverage_evidence_valid"] = coverage_is_valid(
                    session, coverage_step, coverage.payload
                )
            if readonly:
                return deepcopy(payload)
            canonical = _canonical_json(payload)
            row = WorkflowArtifact(
                id=str(uuid4()),
                workflow_id=chapter.workflow_id,
                step_id=chapter.step_id,
                kind="chapter_validation",
                ordinal=chapter.ordinal,
                text_content=None,
                payload=payload,
                visible_char_count=chapter.visible_char_count,
                content_hash=sha256(canonical.encode("utf-8")).hexdigest(),
            )
            session.add(row)
            session.commit()
        return deepcopy(row.payload)

    def _ensure_review_evidence(self, step_id: str) -> None:
        to_index: list[str] = []
        with self._session_factory() as session:
            step = session.get(WorkflowStep, step_id)
            if step is None or step.kind != "REVIEWING":
                raise ValueError("review evidence requires a reviewer step")
            workflow = session.get(GenerationWorkflow, step.workflow_id)
            if workflow is None:
                raise ValueError("workflow not found")
            prior_review = session.scalar(
                select(WorkflowArtifact)
                .where(
                    WorkflowArtifact.workflow_id == workflow.id,
                    WorkflowArtifact.step_id == step.id,
                    WorkflowArtifact.kind == "batch_review",
                )
                .order_by(WorkflowArtifact.created_at, WorkflowArtifact.id)
            )
            if prior_review is None:
                session.rollback()
                return
            queries = prior_review.payload.get("evidence_queries")
            if not isinstance(queries, list) or not queries:
                session.rollback()
                return
            existing = session.scalars(
                select(WorkflowArtifact).where(
                    WorkflowArtifact.workflow_id == workflow.id,
                    WorkflowArtifact.step_id == step.id,
                    WorkflowArtifact.kind == "review_evidence_excerpt",
                )
            ).all()
            existing_queries = {
                artifact.payload["query"].strip()
                for artifact in existing
                if isinstance(artifact.payload.get("query"), str)
                and artifact.payload["query"].strip()
            }
            to_index.extend(artifact.id for artifact in existing)
            index = ContextIndexService(session)
            searchable = set(SOURCE_LAYERS) - EXCERPT_SOURCE_TYPES
            for query in queries:
                if not isinstance(query, str):
                    continue
                normalized_query = query.strip()
                if not normalized_query or normalized_query in existing_queries:
                    continue
                rows = index.search(
                    workflow.project_id, normalized_query, searchable, limit=2
                )
                for row in rows:
                    match_at = row.text.find(normalized_query)
                    center = match_at if match_at >= 0 else 0
                    start = max(0, center - MAX_L7_VISIBLE_CHARACTERS // 3)
                    end = min(len(row.text), start + MAX_L7_VISIBLE_CHARACTERS)
                    start = max(0, end - MAX_L7_VISIBLE_CHARACTERS)
                    excerpt = row.text[start:end]
                    if not excerpt:
                        continue
                    payload = {
                        "query": normalized_query,
                        "explicitly_requested": True,
                        "canonical_source_type": row.source_type,
                        "canonical_source_id": row.source_id,
                        "excerpt_start": start,
                        "excerpt_end": end,
                    }
                    artifact = WorkflowArtifact(
                        id=str(uuid4()),
                        workflow_id=workflow.id,
                        step_id=step.id,
                        kind="review_evidence_excerpt",
                        ordinal=None,
                        text_content=excerpt,
                        payload=payload,
                        visible_char_count=count_visible_characters(excerpt),
                        content_hash=sha256(excerpt.encode("utf-8")).hexdigest(),
                    )
                    session.add(artifact)
                    to_index.append(artifact.id)
                existing_queries.add(normalized_query)
            if session.new:
                session.commit()
            else:
                session.rollback()
        for artifact_id in dict.fromkeys(to_index):
            with self._session_factory() as session:
                ContextIndexService(session).index_workflow_artifact(artifact_id)

    def _ensure_summary_indexes(self, workflow_id: str) -> None:
        with self._session_factory() as session:
            artifact_ids = session.scalars(
                select(WorkflowArtifact.id)
                .join(
                    WorkflowStep,
                    WorkflowStep.active_artifact_id == WorkflowArtifact.id,
                )
                .where(
                    WorkflowArtifact.workflow_id == workflow_id,
                    WorkflowArtifact.kind == "chapter_summary_delta",
                    WorkflowStep.status == "COMPLETED",
                )
                .order_by(WorkflowArtifact.ordinal)
            ).all()
            indexed_ids = set(
                session.scalars(
                    select(ContextSource.source_id).where(
                        ContextSource.state_scope == f"workflow:{workflow_id}",
                        ContextSource.source_type == "chapter_summary_delta",
                        ContextSource.source_id.in_(artifact_ids),
                    )
                ).all()
            )
            session.rollback()
        for artifact_id in artifact_ids:
            if artifact_id in indexed_ids:
                continue
            with self._session_factory() as session:
                ContextIndexService(session).index_workflow_artifact(artifact_id)

    def _create_candidate_batch(self, step: WorkflowStep) -> AdvanceResult:
        with self._session_factory() as session:
            persisted_step = session.get(WorkflowStep, step.id)
            workflow = (
                session.get(GenerationWorkflow, persisted_step.workflow_id)
                if persisted_step is not None
                else None
            )
            if persisted_step is None or workflow is None:
                raise ValueError("candidate batch step is invalid")
            self._require_candidate_lease(persisted_step)
            from ainovel.services.partial_approval import active_segment, PartialApprovalService
            segment = active_segment(session, workflow.id)
            if segment and segment.artifact_manifest.get("candidate_step_id") == step.id:
                result = PartialApprovalService(session).create_candidate(workflow.id, step.id, now=self._clock.now())
                return AdvanceResult(result.id, result.status, step.kind, "author", result.candidate_batch_id)
            from ainovel.services.partial_approval import legacy_batch
            batch = legacy_batch(session, workflow.id)
            batch_id = batch.id if batch is not None else None
            batch_status = batch.status if batch is not None else None
            workflow_id = workflow.id
            project_id = workflow.project_id
            outline_id = workflow.base_outline_version_id
            planned_chapters = workflow.requested_chapters
            session.rollback()

        if batch_id is None:
            try:
                with self._session_factory() as session:
                    batch = BatchService(session).create(
                        project_id,
                        outline_id,
                        planned_chapters,
                        source_workflow_id=workflow_id,
                    )
                    batch_id = batch.id
                    batch_status = batch.status
            except Exception:
                with self._session_factory() as session:
                    batch = legacy_batch(session, workflow_id)
                    batch_id = batch.id if batch is not None else None
                    batch_status = batch.status if batch is not None else None
                    session.rollback()
                if batch_id is None:
                    raise

        if batch_status in {"approved", "rejected"}:
            return self._reconcile_terminal_candidate(workflow_id, step.kind)

        if batch_status == "draft":
            reconcile = self._workflow_service()
            try:
                reconcile.reconcile_batch_decision(workflow_id)
            finally:
                reconcile.session.close()

        with self._session_factory() as session:
            writers = session.scalars(
                select(WorkflowArtifact)
                .join(
                    WorkflowStep,
                    WorkflowStep.active_artifact_id == WorkflowArtifact.id,
                )
                .where(
                    WorkflowArtifact.workflow_id == workflow_id,
                    WorkflowArtifact.kind == "chapter_draft",
                    WorkflowStep.status == "COMPLETED",
                )
                .order_by(WorkflowArtifact.ordinal)
            ).all()
            summaries = {
                artifact.ordinal: artifact
                for artifact in session.scalars(
                    select(WorkflowArtifact)
                    .join(
                        WorkflowStep,
                        WorkflowStep.active_artifact_id == WorkflowArtifact.id,
                    )
                    .where(
                        WorkflowArtifact.workflow_id == workflow_id,
                        WorkflowArtifact.kind == "chapter_summary_delta",
                        WorkflowStep.status == "COMPLETED",
                    )
                ).all()
            }
            if [artifact.ordinal for artifact in writers] != list(
                range(1, planned_chapters + 1)
            ) or set(summaries) != set(range(1, planned_chapters + 1)):
                raise ValueError("candidate batch requires every validated chapter")
            copies = [
                (
                    artifact.ordinal,
                    artifact.payload["title"],
                    artifact.payload["body"],
                    deepcopy(summaries[artifact.ordinal].payload["state_delta"]),
                )
                for artifact in writers
            ]
            session.rollback()

        for ordinal, title, body, state_delta in copies:
            with self._session_factory() as session:
                existing = session.scalar(
                    select(Chapter).where(
                        Chapter.batch_id == batch_id,
                        Chapter.ordinal == ordinal,
                    )
                )
                if existing is not None:
                    if (
                        existing.title != title
                        or existing.body != body
                        or existing.state_delta != state_delta
                    ):
                        raise ValueError("candidate chapter conflicts with workflow artifact")
                    session.rollback()
                    continue
                BatchService(session).save_candidate_chapter(
                    batch_id, ordinal, title, body, state_delta
                )

        terminal_status = False
        with self._session_factory() as session:
            persisted_batch = BatchService(session).get(batch_id)
            if persisted_batch.status == "draft":
                persisted_batch = BatchService(session).mark_ready(batch_id)
            if persisted_batch.status in {"approved", "rejected"}:
                terminal_status = True
                session.rollback()
            elif persisted_batch.status != "ready_for_review":
                session.rollback()
                raise ValueError("candidate batch is not reconcilable")
        if terminal_status:
            return self._reconcile_terminal_candidate(workflow_id, step.kind)

        with self._session_factory() as session:
            current_step = session.get(WorkflowStep, step.id)
            if current_step is None:
                raise ValueError("candidate batch step is missing")
            self._require_candidate_lease(current_step)
            session.rollback()
        final_reconcile = self._workflow_service()
        try:
            final_reconcile.reconcile_batch_decision(workflow_id)
        finally:
            final_reconcile.session.close()
        current = self._current_result(workflow_id)
        return AdvanceResult(
            workflow_id=current.workflow_id,
            status=current.status,
            completed_step=step.kind,
            waiting_for=current.waiting_for,
            candidate_batch_id=current.candidate_batch_id,
        )

    def _reconcile_terminal_candidate(
        self, workflow_id: str, completed_step: str
    ) -> AdvanceResult:
        terminal_reconcile = self._workflow_service()
        try:
            terminal_reconcile.reconcile_batch_decision(workflow_id)
        finally:
            terminal_reconcile.session.close()
        current = self._current_result(workflow_id)
        return AdvanceResult(
            workflow_id=current.workflow_id,
            status=current.status,
            completed_step=completed_step,
            waiting_for=current.waiting_for,
            candidate_batch_id=current.candidate_batch_id,
        )

    def _require_candidate_lease(self, step: WorkflowStep) -> None:
        if (
            step.kind != "CREATING_CANDIDATE_BATCH"
            or step.status != "RUNNING"
            or step.lease_owner != self._worker_id
            or step.lease_expires_at is None
            or step.lease_expires_at <= self._clock.now()
            or step.active_artifact_id is not None
        ):
            raise ValueError("candidate batch lease conflict")
