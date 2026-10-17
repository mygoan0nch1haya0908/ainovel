"""Explicit proof of an unchanged approved plan; no synthetic author approval."""
from copy import deepcopy
from uuid import uuid4
from sqlalchemy import select, update
from ainovel.models import (AuthorRevision, PlanDecision, WorkflowArtifact, WorkflowStep,
    GenerationWorkflow, NovelProject, AuditEvent)


def approved_plan_evidence(session, workflow_id, plan, visited=None):
    from ainovel.services.author_revisions import fingerprint
    visited = set() if visited is None else visited
    if workflow_id in visited:
        return None
    visited.add(workflow_id)
    if not plan or plan.workflow_id != workflow_id or plan.kind != 'batch_plan':
        return None
    active = session.get(WorkflowStep, plan.step_id)
    if (not active or active.workflow_id != workflow_id or active.kind != 'PLANNING'
            or active.status != 'COMPLETED' or active.active_artifact_id != plan.id
            or fingerprint(dict(kind=plan.kind, ordinal=plan.ordinal, text_content=plan.text_content,
                payload=plan.payload, visible_char_count=plan.visible_char_count)) != plan.content_hash):
        return None
    approval = session.scalar(select(PlanDecision.id).where(
        PlanDecision.workflow_id == workflow_id, PlanDecision.decision == 'approved'))
    if approval:
        audit = session.scalar(select(AuditEvent).where(AuditEvent.entity_id == workflow_id,
            AuditEvent.action == 'plan_approved'))
        return approval if audit and audit.details.get('plan_artifact_id') == plan.id else None
    revision = session.scalar(select(AuthorRevision).where(AuthorRevision.child_workflow_id == workflow_id))
    if not revision or revision.kind != 'content' or revision.changes_plan or revision.status == 'DRAFT':
        return None
    snap = revision.source_snapshot
    source = session.get(WorkflowArtifact, snap['plan_artifact_id'])
    if (not source or source.workflow_id != revision.source_workflow_id
            or fingerprint(plan.payload) != fingerprint(snap['plan'])
            or fingerprint(source.payload) != fingerprint(snap['plan'])
            or source.content_hash != snap['baseline']['plan_hash']):
        return None
    evidence = approved_plan_evidence(session, revision.source_workflow_id, source, visited)
    return evidence if evidence == snap['baseline'].get('approval_id') else None


def inherit_approved_plan(session, revision, child):
    from ainovel.services.workflows import WorkflowService, validate_stage_plan
    source = session.get(WorkflowArtifact, revision.source_snapshot['plan_artifact_id'])
    evidence = approved_plan_evidence(session, revision.source_workflow_id, source)
    if evidence != revision.source_snapshot['baseline'].get('approval_id') or not evidence:
        raise ValueError('source approved plan proof missing')
    validate_stage_plan(session, child.id, source.payload)
    step = session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id == child.id, WorkflowStep.kind == 'PLANNING'))
    artifact = WorkflowArtifact(id=str(uuid4()), workflow_id=child.id, step_id=step.id,
        kind='batch_plan', ordinal=None, payload=deepcopy(source.payload), content_hash=source.content_hash)
    session.add(artifact)
    session.flush()
    step.status, step.active_artifact_id = 'COMPLETED', artifact.id
    child.status, child.current_position = 'GENERATING_CHAPTERS', 1
    child.revision += 1
    position = 1
    service = WorkflowService(session)
    for ordinal in range(1, child.requested_chapters+1):
        kinds = ['WRITING']
        if child.generation_version == 2 and ordinal in revision.chapter_ordinals:
            kinds.append('VALIDATING_CHAPTER')
        kinds.append('SUMMARIZING')
        for kind in kinds:
            session.add(service._new_step(child.id, kind, ordinal, position))
            position += 1
    for kind in ('REVIEWING', 'CREATING_CANDIDATE_BATCH'):
        session.add(service._new_step(child.id, kind, None, position))
        position += 1
    session.add(AuditEvent(id=str(uuid4()), project_id=child.project_id, entity_type='workflow',
        entity_id=child.id, action='plan_inherited', actor='system', details={
            'revision_id': revision.id, 'source_plan_id': source.id, 'source_approval_id': evidence,
            'source_plan_hash': source.content_hash}))
    session.flush()


def preflight_reuse(session, revision):
    from ainovel.services.counting import count_visible_characters
    workflow = session.get(GenerationWorkflow, revision.source_workflow_id)
    for chapter in revision.source_snapshot['chapters']:
        if chapter['ordinal'] in revision.chapter_ordinals:
            continue
        artifact = session.scalar(select(WorkflowArtifact).join(WorkflowStep,
            WorkflowStep.active_artifact_id == WorkflowArtifact.id).where(
            WorkflowArtifact.workflow_id == workflow.id, WorkflowArtifact.kind == 'chapter_draft',
            WorkflowArtifact.ordinal == chapter['ordinal'], WorkflowStep.status == 'COMPLETED'))
        if (not artifact or artifact.payload != dict(title=chapter['title'], body=chapter['body'])
                or not 4500 <= count_visible_characters(chapter['body']) <= 6000):
            raise ValueError('source reuse artifact changed; select the affected chapter for revision')
        if workflow.generation_version == 2 and not original_coverage_evidence(session, artifact):
            raise ValueError('source reuse coverage unavailable; select the affected chapter for revision')


def reuse_unselected_chapter(session, claim, worker_id, now):
    """Copy a previously validated, unchanged chapter without inventing a model attempt."""
    from ainovel.services.revision_context import build_revision_input
    from ainovel.services.author_revisions import fingerprint
    from ainovel.services.counting import count_visible_characters
    revision = session.scalar(select(AuthorRevision).where(AuthorRevision.child_workflow_id == claim.workflow_id))
    if not revision or revision.kind != 'content' or revision.changes_plan or claim.ordinal in revision.chapter_ordinals:
        return False
    build_revision_input(session, claim.workflow_id, 'reuse_validation', claim.ordinal)
    workflow = session.get(GenerationWorkflow, claim.workflow_id)
    project = session.get(NovelProject, workflow.project_id)
    step = session.get(WorkflowStep, claim.id)
    plan_step = session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id == workflow.id, WorkflowStep.kind == 'PLANNING'))
    plan = session.get(WorkflowArtifact, plan_step.active_artifact_id)
    if not approved_plan_evidence(session, workflow.id, plan):
        raise ValueError('inherited approval unavailable')
    chapter = next(c for c in revision.source_snapshot['chapters'] if c['ordinal'] == claim.ordinal)
    count = count_visible_characters(chapter['body'])
    if fingerprint(chapter['body']) != chapter['content_hash'] or not 4500 <= count <= 6000:
        raise ValueError('reused chapter integrity failed')
    if (project.active_workflow_id != workflow.id or workflow.current_position != step.position
            or step.status != 'RUNNING' or step.lease_owner != worker_id or step.revision != claim.revision
            or step.lease_expires_at is None or step.lease_expires_at <= now):
        raise ValueError('chapter reuse claim conflict')
    payload = dict(title=chapter['title'], body=chapter['body'])
    source_artifact = session.scalar(select(WorkflowArtifact).join(WorkflowStep,
        WorkflowStep.active_artifact_id == WorkflowArtifact.id).where(
        WorkflowArtifact.workflow_id == revision.source_workflow_id,
        WorkflowArtifact.kind == 'chapter_draft', WorkflowArtifact.ordinal == step.ordinal,
        WorkflowStep.status == 'COMPLETED'))
    if source_artifact is None or source_artifact.payload != payload:
        raise ValueError('source chapter artifact mismatch')
    if workflow.generation_version == 2:
        proofs = original_coverage_evidence(session, source_artifact)
        if proofs is None:
            raise ValueError('source chapter coverage evidence missing')
        for proof in proofs:
            session.add(WorkflowArtifact(id=str(uuid4()), workflow_id=workflow.id, step_id=step.id,
                kind=proof.kind, ordinal=step.ordinal, payload=deepcopy(proof.payload),
                visible_char_count=proof.visible_char_count, content_hash=proof.content_hash))
    artifact = WorkflowArtifact(id=str(uuid4()), workflow_id=workflow.id, step_id=step.id,
        kind='chapter_draft', ordinal=step.ordinal, text_content=chapter['body'], payload=payload,
        visible_char_count=count, content_hash=fingerprint(payload))
    session.add(artifact)
    session.flush()
    changed = session.execute(update(WorkflowStep).where(WorkflowStep.id == step.id,
        WorkflowStep.status == 'RUNNING', WorkflowStep.revision == claim.revision,
        WorkflowStep.lease_owner == worker_id).values(status='COMPLETED', active_artifact_id=artifact.id,
            lease_owner=None, lease_expires_at=None, revision=claim.revision+1))
    moved = session.execute(update(GenerationWorkflow).where(GenerationWorkflow.id == workflow.id,
        GenerationWorkflow.revision == workflow.revision, GenerationWorkflow.current_position == step.position,
        GenerationWorkflow.status == 'GENERATING_CHAPTERS').values(
            current_position=step.position+1, revision=workflow.revision+1))
    if changed.rowcount != 1 or moved.rowcount != 1:
        raise ValueError('chapter reuse conflict')
    session.add(AuditEvent(id=str(uuid4()), project_id=workflow.project_id, entity_type='workflow',
        entity_id=workflow.id, action='chapter_reused', actor='system', details={
            'source_chapter_id': chapter['id'], 'ordinal': step.ordinal, 'body_hash': chapter['content_hash']}))
    session.commit()
    return True


def original_coverage_evidence(session, chapter):
    """Follow exact-text reuse links back to a real coverage check, never a fabricated attempt."""
    from ainovel.services.draft_repair import coverage_is_valid
    visited = set()
    while chapter and chapter.workflow_id not in visited:
        visited.add(chapter.workflow_id)
        step = session.get(WorkflowStep, chapter.step_id)
        coverage = session.scalar(select(WorkflowArtifact).where(
            WorkflowArtifact.workflow_id == chapter.workflow_id, WorkflowArtifact.step_id == chapter.step_id,
            WorkflowArtifact.kind == 'chapter_coverage'))
        validation = session.scalar(select(WorkflowArtifact).where(
            WorkflowArtifact.workflow_id == chapter.workflow_id, WorkflowArtifact.step_id == chapter.step_id,
            WorkflowArtifact.kind == 'chapter_validation'))
        if step and step.kind == 'VALIDATING_CHAPTER' and coverage and validation:
            return (coverage, validation) if coverage_is_valid(session, step, coverage.payload) else None
        revision = session.scalar(select(AuthorRevision).where(AuthorRevision.child_workflow_id == chapter.workflow_id))
        if (not revision or revision.kind != 'content' or revision.changes_plan
                or chapter.ordinal in revision.chapter_ordinals):
            return None
        source = session.scalar(select(WorkflowArtifact).join(WorkflowStep,
            WorkflowStep.active_artifact_id == WorkflowArtifact.id).where(
            WorkflowArtifact.workflow_id == revision.source_workflow_id,
            WorkflowArtifact.kind == 'chapter_draft', WorkflowArtifact.ordinal == chapter.ordinal,
            WorkflowStep.status == 'COMPLETED'))
        source_plan = session.get(WorkflowArtifact, revision.source_snapshot['plan_artifact_id'])
        if not source or source.payload != chapter.payload or not approved_plan_evidence(session, revision.source_workflow_id, source_plan):
            return None
        chapter = source
    return None
