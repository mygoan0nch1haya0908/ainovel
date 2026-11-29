"""Explicit, one-attempt author grants; original counters and approvals are immutable."""
from sqlalchemy import select, update
from ainovel.models import (GenerationWorkflow, WorkflowStep, WorkflowArtifact,
    NovelProject, ProjectLLMClaim, ModelAttempt, AuditEvent)
from ainovel.services.revision_inheritance import approved_plan_evidence
from ainovel.services.llm_diagnostics import enforce_cooldown


def has_retry_grant(session, step, attempt_number, *, include_correction=True):
    if step.kind == 'PLANNING':
        # Saving a larger capacity prepares one new strategy; resume and the
        # existing explicit Run/consent action are still required to dispatch it.
        event = session.scalar(select(AuditEvent).where(AuditEvent.entity_id == step.workflow_id,
            AuditEvent.action == 'output_capacity_updated').order_by(AuditEvent.created_at.desc(),AuditEvent.id.desc()))
        w = session.get(GenerationWorkflow,step.workflow_id)
        if event and w:
            d=event.details
            if (d.get('kind')=='PLANNING' and d.get('step_id')==step.id and d.get('attempt_number')==attempt_number
                    and type(d.get('ceiling')) is int and type(d.get('previous')) is int
                    and (d.get('planning_retry') is True or d['ceiling']>d['previous'])
                    and d['ceiling']==w.planner_output_tokens):
                return True
    actions=('chapter_retry_authorized','correction_recheck_authorized') if include_correction else ('chapter_retry_authorized',)
    events = session.scalars(select(AuditEvent).where(
        AuditEvent.entity_id == step.workflow_id,
        AuditEvent.action.in_(actions))).all()
    for event in events:
        d = event.details
        if d.get('step_id') == step.id and d.get('attempt_number') == attempt_number:
            plan = session.get(WorkflowArtifact, d.get('plan_id'))
            if plan and plan.content_hash == d.get('plan_hash') and approved_plan_evidence(session, step.workflow_id, plan):
                return True
    return False


def continuation_requested(session, workflow_id):
    event = session.scalar(select(AuditEvent).where(
        AuditEvent.entity_id == workflow_id,
        AuditEvent.action == 'chapter_retry_authorized'
    ).order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc()))
    return bool(event and event.details.get('continue_generation'))


def retry_candidate(session, workflow_id, *, clock=None, continue_generation=False):
    from ainovel.services.creation_first import open_blockers
    if open_blockers(session, workflow_id):
        raise ValueError('请先处理作者介入事项')
    from ainovel.services.workflows import WorkflowService, MAX_STEP_ATTEMPTS
    service = WorkflowService(session, clock=clock)
    w = session.get(GenerationWorkflow, workflow_id)
    if not w or w.status not in {'PAUSED_ATTEMPTS', 'PAUSED_PROVIDER'}:
        raise ValueError('retry requires a paused workflow')
    p = session.get(NovelProject, w.project_id)
    step = session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id == w.id, WorkflowStep.position == w.current_position))
    kinds = {'WRITING', 'VALIDATING_CHAPTER', 'SUMMARIZING', 'REVIEWING'} if continue_generation else {'WRITING'}
    if (not p or p.active_workflow_id != w.id or p.active_batch_id or w.candidate_batch_id
            or not service._inputs_are_current(w, p) or not step or step.kind not in kinds
            or step.status != 'PAUSED' or step.active_artifact_id or step.lease_owner or step.lease_expires_at
            or session.get(ProjectLLMClaim, p.id)):
        raise ValueError('chapter retry is unsafe or inputs changed')
    if session.scalar(select(ModelAttempt.id).join(WorkflowStep).where(WorkflowStep.workflow_id == w.id, ModelAttempt.status == 'RUNNING')):
        raise ValueError('model attempt still running')
    count = step.protocol_failure_count if w.generation_version == 2 and step.kind == 'WRITING' else step.attempt_count
    if count < MAX_STEP_ATTEMPTS:
        raise ValueError('use normal resume before attempts are exhausted')
    started = session.scalar(select(AuditEvent).where(AuditEvent.entity_id == w.id, AuditEvent.action == 'workflow_started'))
    if not started or started.details.get('constitution_id') != p.current_constitution_version_id:
        raise ValueError('constitution changed or baseline proof unavailable')
    planning = session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id == w.id, WorkflowStep.kind == 'PLANNING'))
    plan = session.get(WorkflowArtifact, planning.active_artifact_id) if planning and planning.active_artifact_id else None
    if not approved_plan_evidence(session, w.id, plan):
        raise ValueError('unchanged approved plan required')
    input_budget, output_budget = service._step_token_budget(w, step)
    if w.generation_version == 2 and (
        w.model_call_limit is None or w.total_input_token_limit is None or w.total_output_token_limit is None
        or w.model_calls_used >= w.model_call_limit
        or w.actual_input_tokens + input_budget > w.total_input_token_limit
        or w.actual_output_tokens + output_budget > w.total_output_token_limit):
        raise ValueError('remaining task budget is insufficient')
    enforce_cooldown(session, w.id, service.clock.now())
    return w, step, plan


def authorize_chapter_retry(session, workflow_id, expected_revision, actor, *, clock=None, continue_generation=False):
    from ainovel.services.workflows import WorkflowService
    try:
        # Serialize competing submissions before checking the author-visible revision.
        session.execute(update(GenerationWorkflow).where(GenerationWorkflow.id == workflow_id)
                        .values(revision=GenerationWorkflow.revision))
        session.expire_all()
        w, step, plan = retry_candidate(session, workflow_id, clock=clock, continue_generation=continue_generation)
        if type(expected_revision) is not int or w.revision != expected_revision or not actor.strip():
            raise ValueError('stale retry confirmation')
        w.status = 'REVIEWING_BATCH' if step.kind == 'REVIEWING' else 'GENERATING_CHAPTERS'
        w.revision += 1
        w.last_error_code = w.last_error_detail = None
        step.status = 'PENDING'
        step.revision += 1
        WorkflowService(session, clock=clock)._add_audit(w.project_id, w.id,
            'chapter_retry_authorized', actor, {'step_id':step.id, 'ordinal':step.ordinal,
                'attempt_number':step.attempt_count+1, 'plan_id':plan.id, 'plan_hash':plan.content_hash,
                'writer_output_tokens':w.writer_output_tokens,
                'continue_generation':continue_generation})
        session.commit()
        return w
    except Exception:
        session.rollback()
        raise
