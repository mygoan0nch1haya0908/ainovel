"""Versioned workflow authorization. Installation never sends model requests."""
from uuid import uuid4

from ainovel.models import AuditEvent, GenerationWorkflow
from ainovel.services.character_memory import character_snapshot, CharacterMemoryService

POLICY_KEY = 'automatic_maintenance_v1'


def maintenance_enabled(session, workflow_id: str) -> bool:
    snapshot = character_snapshot(session, workflow_id)
    return bool(snapshot and snapshot.parameters.get(POLICY_KEY) is True)


def install_maintenance(session, workflow_id: str, actor: str):
    """Install in caller's transaction; retain original summary snapshots."""
    if not isinstance(actor, str) or not actor.strip():
        raise ValueError('maintenance actor required')
    workflow = session.get(GenerationWorkflow, workflow_id)
    if workflow is None:
        raise ValueError('workflow not found')
    snapshot = CharacterMemoryService(session).install_snapshot(workflow_id)
    if snapshot.parameters.get(POLICY_KEY) is not True:
        event_id = str(uuid4())
        snapshot.parameters = {**snapshot.parameters, POLICY_KEY: True,
                               'maintenance_authorization_id': event_id}
        session.add(AuditEvent(id=event_id, project_id=workflow.project_id,
            entity_type='workflow', entity_id=workflow_id,
            action='writing_maintenance_enabled', actor=actor,
            details={'snapshot_id': snapshot.id, 'policy': POLICY_KEY}))
    session.flush()
    return snapshot


def enable_maintenance(session, workflow_id: str, expected_revision: int, actor: str):
    from ainovel.services.partial_approval import PartialApprovalService
    try:
        workflow = PartialApprovalService(session)._lock(
            workflow_id, expected_revision, actor, allow_segment=True)
        was_enabled = maintenance_enabled(session, workflow_id)
        snapshot = install_maintenance(session, workflow_id, actor)
        if not was_enabled:
            workflow.revision += 1
        session.commit()
        return snapshot
    except Exception:
        session.rollback()
        raise
