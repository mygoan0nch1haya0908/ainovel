"""Explicit, serial legacy extraction; no rewriting of original review artifacts."""
from copy import deepcopy
from hashlib import sha256
from uuid import uuid4
from sqlalchemy import select, func, inspect, update
from ainovel.models import (CharacterBackfillJob, CharacterBackfillItem, WorkflowStep,
    WorkflowArtifact, WorkflowPromptSnapshot, ModelAttempt, NovelProject)
from ainovel.services.partial_approval import PartialApprovalService, active_segment, fingerprint, transactional


def backfill_item(session, step_id):
    if not inspect(session.connection()).has_table('character_backfill_items'):
        return None
    return session.scalar(select(CharacterBackfillItem).where(CharacterBackfillItem.step_id == step_id))


class CharacterBackfillService:
    def __init__(self, session):
        self.session = session
        self.partial = PartialApprovalService(session)

    @transactional
    def prepare(self, workflow_id, ordinals, expected_revision, actor):
        if (not isinstance(ordinals, list) or not 1 <= len(ordinals) <= 5
                or any(type(n) is not int or n < 1 for n in ordinals) or len(set(ordinals)) != len(ordinals)):
            raise ValueError('select one to five distinct chapter numbers')
        w = self.partial._lock(workflow_id, expected_revision, actor, allow_segment=True)
        if self.session.scalar(select(CharacterBackfillJob.id).where(
                CharacterBackfillJob.workflow_id == w.id, CharacterBackfillJob.status == 'ACTIVE')):
            raise ValueError('character extraction already active')
        sources = []
        completed_job = None
        for ordinal in sorted(ordinals):
            body = self.partial._artifact(w.id, 'chapter_draft', ordinal)
            if not body or sha256(body.payload['body'].encode()).hexdigest() != body.content_hash:
                raise ValueError('current completed body required')
            previous = self.session.scalar(select(CharacterBackfillItem).join(CharacterBackfillJob).where(
                CharacterBackfillJob.workflow_id == w.id, CharacterBackfillItem.body_id == body.id,
                CharacterBackfillItem.body_hash == body.content_hash, CharacterBackfillItem.result_artifact_id.is_not(None)))
            if previous:
                completed_job = self.session.get(CharacterBackfillJob, previous.job_id)
            else:
                sources.append((ordinal, body))
        if not sources:
            return completed_job
        from ainovel.agents.correction_contracts import CharacterExtraction
        original = self.session.scalar(select(WorkflowPromptSnapshot).where(
            WorkflowPromptSnapshot.workflow_id == w.id, WorkflowPromptSnapshot.role == 'chapter_summarizer'))
        snapshot = self.session.scalar(select(WorkflowPromptSnapshot).where(
            WorkflowPromptSnapshot.workflow_id == w.id, WorkflowPromptSnapshot.role == 'character_extractor'))
        if not snapshot:
            self.session.add(WorkflowPromptSnapshot(id=str(uuid4()), workflow_id=w.id, role='character_extractor',
                prompt_version_id=original.prompt_version_id,
                parameters={**deepcopy(original.parameters), 'max_input_tokens': w.summarizer_input_tokens,
                            'max_output_tokens': w.summarizer_output_tokens},
                output_schema=CharacterExtraction.model_json_schema(),
                prompt_body='仅返回 character_observations JSON。提取正文明确出现的人物，身份不确定留空，entity_id=null。'
                '引用 body_source 的 ID 与哈希，source_type=chapter_draft，field_path=/body。'
                'start/end 为 Python Unicode 字符位置，quote 必须逐字相同。最多30项，不返回正文、摘要或分析。'))
        segment = active_segment(self.session, w.id)
        plan = self.partial._plan(w.id)
        job = CharacterBackfillJob(id=str(uuid4()), workflow_id=w.id, status='ACTIVE', actor=actor,
            bindings={'status': w.status, 'position': w.current_position,
                'plan_id': plan.id, 'plan_hash': fingerprint(plan.payload),
                'segment_id': segment.id if segment else None,
                'segment_hash': fingerprint(segment.artifact_manifest) if segment else None})
        self.session.add(job)
        self.session.flush()
        position = self.session.scalar(select(func.max(WorkflowStep.position)).where(WorkflowStep.workflow_id == w.id)) + 1
        for offset, (ordinal, body) in enumerate(sources):
            step = WorkflowStep(id=str(uuid4()), workflow_id=w.id, kind='EXTRACTING_CHARACTERS',
                ordinal=-(position+offset), position=position+offset, status='PENDING', attempt_count=0, revision=1)
            self.session.add(step)
            self.session.flush()
            self.session.add(CharacterBackfillItem(id=str(uuid4()), job_id=job.id, ordinal=ordinal,
                body_id=body.id, body_hash=body.content_hash, step_id=step.id))
        w.current_position = position
        w.status = 'REVIEWING_BATCH'
        w.revision += 1
        self.partial._audit(w, 'character_backfill_authorized', actor,
            {'job_id': job.id, 'ordinals': [ordinal for ordinal, _ in sources], 'maximum_calls': len(sources)})
        return job

    def _bound(self, step_id):
        item = backfill_item(self.session, step_id)
        job = self.session.get(CharacterBackfillJob, item.job_id) if item else None
        if not job or job.status != 'ACTIVE':
            raise ValueError('no active extraction authorization')
        w = self.partial._workflow(job.workflow_id)
        project = self.session.get(NovelProject, w.project_id)
        from ainovel.services.workflows import WorkflowService
        if project.active_workflow_id != w.id or not WorkflowService(self.session)._inputs_are_current(w, project):
            raise ValueError('workflow ownership or inputs changed')
        plan = self.partial._plan(w.id)
        segment = active_segment(self.session, w.id)
        if (plan.id != job.bindings['plan_id'] or fingerprint(plan.payload) != job.bindings['plan_hash']
                or (segment.id if segment else None) != job.bindings['segment_id']
                or (fingerprint(segment.artifact_manifest) if segment else None) != job.bindings['segment_hash']):
            raise ValueError('review scope changed')
        body = self.partial._artifact(w.id, 'chapter_draft', item.ordinal)
        if not body or body.id != item.body_id or body.content_hash != item.body_hash or sha256(body.payload['body'].encode()).hexdigest() != item.body_hash:
            raise ValueError('extraction body changed')
        return item, job, w, body

    def request_payload(self, step_id):
        item, job, w, body = self._bound(step_id)
        step = self.session.get(WorkflowStep, step_id)
        if step.attempt_count:
            raise ValueError('extraction request already reserved; no automatic resend')
        return {'chapter': deepcopy(body.payload), 'ordinal': item.ordinal,
                'body_source': {'source_id': body.id, 'source_version': body.content_hash,
                                'content_hash': body.content_hash, 'field_path': '/body'}}

    def register(self, step_id, artifact_id):
        item, job, w, body = self._bound(step_id)
        from ainovel.services.character_memory import CharacterMemoryService
        return CharacterMemoryService(self.session).register_extraction(artifact_id, body.id, item.ordinal)

    @transactional
    def complete(self, step_id, artifact_id):
        self.complete_in_transaction(step_id, artifact_id)

    def complete_in_transaction(self, step_id, artifact_id):
        item, job, w, body = self._bound(step_id)
        step = self.session.get(WorkflowStep, step_id)
        if step.status != 'COMPLETED' or step.active_artifact_id != artifact_id:
            raise ValueError('saved extraction required')
        item.result_artifact_id = artifact_id
        self.session.flush()
        pending = self.session.scalar(select(CharacterBackfillItem).where(
            CharacterBackfillItem.job_id == job.id, CharacterBackfillItem.result_artifact_id.is_(None))
            .order_by(CharacterBackfillItem.ordinal))
        if pending:
            next_step = self.session.get(WorkflowStep, pending.step_id)
            w.current_position = next_step.position
            w.status = 'REVIEWING_BATCH'
        else:
            job.status = 'COMPLETED'
            w.current_position = job.bindings['position']
            w.status = job.bindings['status']
        job.revision += 1
        w.revision += 1

    @transactional
    def fail(self, step_id):
        item = backfill_item(self.session, step_id)
        job = self.session.get(CharacterBackfillJob, item.job_id) if item else None
        if not job or job.status != 'ACTIVE':
            return
        w = self.partial._workflow(job.workflow_id)
        job.status = 'FAILED'
        job.revision += 1
        if w.status not in {'PAUSED_STALE_VERSION', 'CANCELLED', 'FAILED', 'COMPLETED', 'REJECTED'}:
            w.current_position = job.bindings['position']
            w.status = job.bindings['status']
        w.revision += 1

    @transactional
    def reject_unowned_response(self, attempt_id, response):
        """Account for a received response without changing the project's new owner."""
        attempt = self.session.get(ModelAttempt, attempt_id)
        step = self.session.get(WorkflowStep, attempt.step_id) if attempt else None
        item = backfill_item(self.session, step.id) if step and step.kind == 'EXTRACTING_CHARACTERS' else None
        job = self.session.get(CharacterBackfillJob, item.job_id) if item else None
        if not job or job.status != 'ACTIVE' or attempt.status != 'RUNNING' or step.attempt_count != attempt.attempt_number:
            return False
        w = self.partial._workflow(job.workflow_id)
        project = self.session.get(NovelProject, w.project_id)
        if project and project.active_workflow_id == w.id:
            return False
        claimed = self.session.execute(update(ModelAttempt).where(
            ModelAttempt.id == attempt_id, ModelAttempt.status == 'RUNNING').values(
                status='FAILED', provider_response_id=response.provider_response_id,
                input_tokens=response.input_tokens, output_tokens=response.output_tokens,
                latency_ms=response.latency_ms, error_code='stale_workflow_owner',
                error_detail='Project ownership changed while the extraction response was pending; result rejected.'))
        if claimed.rowcount != 1:
            return False
        job.status = 'FAILED'
        job.revision += 1
        if step.status == 'RUNNING' and step.active_artifact_id is None:
            step.status = 'PAUSED'
            step.lease_owner = step.lease_expires_at = None
            step.revision += 1
        w.actual_input_tokens += response.input_tokens or 0
        w.actual_output_tokens += response.output_tokens or 0
        if w.status not in {'CANCELLED', 'FAILED', 'COMPLETED', 'REJECTED'}:
            w.status = 'PAUSED_STALE_VERSION'
            w.current_position = job.bindings['position']
            w.last_error_code = 'stale_workflow_owner'
            w.last_error_detail = '项目归属在请求期间变化；已记录返回用量，未保存人物结果。'
        w.revision += 1
        self.partial._audit(w, 'character_backfill_response_rejected', 'system',
            {'attempt_id': attempt_id, 'job_id': job.id, 'reason': 'stale_workflow_owner'})
        return True

    def recover(self, job_id, expected_revision, actor):
        job = self.session.get(CharacterBackfillJob, job_id)
        if not job or job.status != 'ACTIVE':
            raise ValueError('no active job to recover')
        w = self.partial._workflow(job.workflow_id)
        self.partial._lock(w.id, expected_revision, actor, allow_segment=True)
        step = self.session.scalar(select(WorkflowStep).where(
            WorkflowStep.workflow_id == w.id, WorkflowStep.position == w.current_position))
        attempt = self.session.scalar(select(ModelAttempt).where(ModelAttempt.step_id == step.id)
            .order_by(ModelAttempt.attempt_number.desc()))
        self.session.commit()
        if step.status == 'COMPLETED' and step.active_artifact_id:
            self.complete(step.id, step.active_artifact_id)
        elif attempt and attempt.status == 'FAILED':
            self.fail(step.id)
        else:
            raise ValueError('no saved extraction result; unknown request was not resent')
