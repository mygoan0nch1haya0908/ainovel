"""Remove failed-call details, never accounting rows or generated artifacts."""
from uuid import uuid4
from sqlalchemy import delete, exists, select, update, func
from ainovel.models import AuditEvent, GenerationWorkflow, ModelAttempt, ProjectLLMClaim, WorkflowStep, WorkflowArtifact

DELETED = 'failure_details_deleted'


def visible_failures(workflow_id):
    removed = exists(select(AuditEvent.id).where(
        AuditEvent.entity_type == 'model_attempt', AuditEvent.entity_id == ModelAttempt.id,
        AuditEvent.action == DELETED))
    return select(ModelAttempt).join(WorkflowStep).where(
        WorkflowStep.workflow_id == workflow_id, ModelAttempt.status == 'FAILED', ~removed
    ).order_by(ModelAttempt.created_at.desc(), ModelAttempt.id.desc())


def failure_page(session, workflow_id, page=0):
    query = visible_failures(workflow_id)
    total = session.scalar(select(func.count()).select_from(query.order_by(None).subquery()))
    rows = session.scalars(query.offset(page * 3).limit(3)).all()
    return rows, total


def clear_failure_details(session, workflow_id, *, attempt_id=None, older=False):
    try:
        # Serialize with workflow mutations before checking running calls.
        locked = session.execute(update(GenerationWorkflow).where(GenerationWorkflow.id == workflow_id)
                                 .values(revision=GenerationWorkflow.revision))
        if locked.rowcount != 1:
            raise ValueError('workflow missing')
        session.expire_all()
        workflow = session.get(GenerationWorkflow, workflow_id)
        if session.get(ProjectLLMClaim, workflow.project_id) or session.scalar(
            select(WorkflowStep.id).where(WorkflowStep.workflow_id == workflow_id, WorkflowStep.status == 'RUNNING').limit(1)
        ):
            raise ValueError('running requests cannot be cleared')
        query = visible_failures(workflow_id)
        if older:
            rows = session.scalars(query.offset(3)).all()
        else:
            row = session.scalar(query.where(ModelAttempt.id == attempt_id))
            if row is None:
                raise ValueError('only visible failed attempts may be cleared')
            rows = [row]
        latest = session.scalar(select(ModelAttempt.id).join(WorkflowStep).where(
            WorkflowStep.workflow_id == workflow_id, ModelAttempt.status == 'FAILED'
        ).order_by(ModelAttempt.created_at.desc(), ModelAttempt.id.desc()).limit(1))
        for row in rows:
            row.error_detail = None
            session.execute(delete(WorkflowArtifact).where(WorkflowArtifact.workflow_id==workflow_id,
                WorkflowArtifact.kind=='memory_patch_recovery',
                WorkflowArtifact.payload['attempt_id'].as_string()==row.id))
            # Keep the audit identity, cooldown, token accounting and retry boundaries.
            events = session.scalars(select(AuditEvent).where(AuditEvent.entity_id == workflow_id,
                AuditEvent.action == 'llm_call_failed', AuditEvent.details['attempt_id'].as_string() == row.id)).all()
            for event in events:
                event.details = {k:v for k,v in event.details.items() if k != 'diagnostic'}
            session.add(AuditEvent(id=str(uuid4()), project_id=workflow.project_id,
                entity_type='model_attempt', entity_id=row.id, action=DELETED, actor='author',
                details={'workflow_id':workflow_id,'error_code':row.error_code,'accounting_preserved':True}))
            if row.id == latest and workflow.last_error_detail and workflow.last_error_code == row.error_code:
                workflow.last_error_detail = '失败详情已清理；失败状态和用量记录仍保留。'
        session.commit()
        return len(rows)
    except Exception:
        session.rollback()
        raise
