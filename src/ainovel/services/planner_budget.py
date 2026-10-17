"""Explicit budget update for unused, paused planning workflows; never dispatches."""
from uuid import uuid4
from sqlalchemy import select, update
from ainovel.models import (GenerationWorkflow, WorkflowStep, WorkflowPromptSnapshot,
    ModelAttempt, ModelProfileVersion, NovelProject, ProjectLLMClaim, AuditEvent)
from ainovel.context.budget import effective_input_capacity


def update_planner_input(session, workflow_id: str, expected_revision: int, limit: int, actor: str, *, output_limit: int | None = None):
    if type(limit) is not int or limit <= 0:
        raise ValueError('input limit must be a positive integer')
    if output_limit is not None and (type(output_limit) is not int or output_limit <= 0):
        raise ValueError('output limit must be a positive integer')
    session.execute(update(GenerationWorkflow).where(GenerationWorkflow.id == workflow_id)
        .values(revision=GenerationWorkflow.revision))
    session.expire_all()
    workflow = session.get(GenerationWorkflow, workflow_id)
    if workflow is None:
        raise ValueError('workflow not found')
    session.execute(update(NovelProject).where(NovelProject.id == workflow.project_id).values(title=NovelProject.title))
    session.expire_all()
    steps = session.scalars(select(WorkflowStep).where(WorkflowStep.workflow_id == workflow_id)).all()
    attempts = session.scalar(select(ModelAttempt.id).join(WorkflowStep).where(WorkflowStep.workflow_id == workflow_id))
    if (workflow.revision != expected_revision or workflow.status != 'PAUSED_CONTEXT_OVERFLOW'
            or workflow.model_calls_used or attempts or len(steps) != 1 or steps[0].kind != 'PLANNING'
            or steps[0].status != 'PAUSED' or steps[0].attempt_count or steps[0].lease_owner
            or steps[0].lease_expires_at or session.get(ProjectLLMClaim, workflow.project_id)):
        raise ValueError('only unused paused planning workflows may change input budget')
    snapshot = session.scalar(select(WorkflowPromptSnapshot).where(
        WorkflowPromptSnapshot.workflow_id == workflow_id, WorkflowPromptSnapshot.role == 'batch_planner'))
    profile = session.get(ModelProfileVersion, workflow.model_profile_version_id) if workflow.model_profile_version_id else None
    if snapshot is None or profile is None or profile.model_name != workflow.model_name:
        raise ValueError('a matching configured model profile is required')
    output = snapshot.parameters['max_output_tokens'] if output_limit is None else output_limit
    if (output > profile.output_limit or effective_input_capacity(limit, profile.context_limit, output) != limit
            or (workflow.total_input_token_limit is not None and workflow.actual_input_tokens + limit > workflow.total_input_token_limit)
            or (workflow.total_output_token_limit is not None and workflow.actual_output_tokens + output > workflow.total_output_token_limit)):
        raise ValueError('input limit exceeds model capacity or remaining task budget')
    before = dict(workflow=workflow.planner_input_tokens, snapshot=snapshot.parameters['max_input_tokens'],
        workflow_output=workflow.planner_output_tokens, snapshot_output=snapshot.parameters['max_output_tokens'])
    workflow.planner_input_tokens = limit
    workflow.planner_output_tokens = output
    snapshot.parameters = {**snapshot.parameters, 'max_input_tokens': limit, 'max_output_tokens': output}
    workflow.revision += 1
    session.add(AuditEvent(id=str(uuid4()), project_id=workflow.project_id, entity_type='workflow',
        entity_id=workflow.id, action='planner_input_budget_updated', actor=actor,
        details=dict(previous=before, input_limit=limit, output_limit=output, revision=workflow.revision)))
    session.flush()
    return workflow
