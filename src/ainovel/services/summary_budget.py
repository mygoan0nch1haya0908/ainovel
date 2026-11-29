"""Explicit, transactional summary budget update for an idle paused workflow."""
from uuid import uuid4
from sqlalchemy import select

from ainovel.context.budget import effective_input_capacity
from ainovel.models import WorkflowPromptSnapshot, WorkflowStep, ModelProfileVersion, AuditEvent
from ainovel.services.partial_approval import PartialApprovalService


def update_summary_output(session, workflow_id: str, expected_revision: int, limit: int, actor: str):
    """Update both protocols, leaving progress, usage and aggregate limits intact."""
    try:
        if type(limit) is not int or not 0 < limit <= 64000:
            raise ValueError('summary output limit must be an integer between 1 and 64000')
        w = PartialApprovalService(session)._lock(workflow_id, expected_revision, actor, allow_segment=True)
        if session.scalar(select(WorkflowStep.id).where(WorkflowStep.workflow_id == w.id,
                (WorkflowStep.lease_owner.is_not(None) | WorkflowStep.lease_expires_at.is_not(None)))):
            raise ValueError('workflow still has a model lease')
        snapshots = list(session.scalars(select(WorkflowPromptSnapshot).where(
            WorkflowPromptSnapshot.workflow_id == w.id,
            WorkflowPromptSnapshot.role.in_(('chapter_summarizer', 'chapter_summarizer_characters')))))
        if not any(s.role == 'chapter_summarizer' for s in snapshots):
            raise ValueError('original summary snapshot missing')
        profile = session.get(ModelProfileVersion, w.model_profile_version_id) if w.model_profile_version_id else None
        if profile is None or profile.model_name != w.model_name:
            raise ValueError('a matching configured model profile is required')
        inputs = [w.summarizer_input_tokens] + [s.parameters.get('max_input_tokens') for s in snapshots]
        if (limit > profile.output_limit or any(type(n) is not int or n <= 0 or
                effective_input_capacity(n, profile.context_limit, limit) != n for n in inputs)):
            raise ValueError('summary budget exceeds model capacity')
        if w.generation_version == 2 and (
                w.model_call_limit is None or w.model_calls_used >= w.model_call_limit
                or w.total_input_token_limit is None or w.actual_input_tokens + max(inputs) > w.total_input_token_limit
                or w.total_output_token_limit is None or w.actual_output_tokens + limit > w.total_output_token_limit):
            raise ValueError('remaining task budget is insufficient')
        before = {'workflow_output': w.summarizer_output_tokens,
                  'snapshots': {s.id: s.parameters.get('max_output_tokens') for s in snapshots}}
        w.summarizer_output_tokens = limit
        for snapshot in snapshots:
            snapshot.parameters = {**snapshot.parameters, 'max_output_tokens': limit}
        w.revision += 1
        session.add(AuditEvent(id=str(uuid4()), project_id=w.project_id, entity_type='workflow', entity_id=w.id,
            action='summary_output_budget_updated', actor=actor,
            details={'previous':before, 'output_limit':limit, 'revision':w.revision}))
        session.commit()
        return w
    except Exception:
        session.rollback()
        raise
