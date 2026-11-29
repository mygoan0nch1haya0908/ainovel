"""Author-only local repair. Failed model evidence and model caches stay untouched."""
from copy import deepcopy
import json
from uuid import uuid4
from sqlalchemy import select, update
from ainovel.models import (MemoryExtractionAttempt, MemoryExtractionChunk, MemoryExtractionRepair,
    MemoryExtractionAuthorization, NovelProject, ProjectLLMClaim, AuditEvent)
from ainovel.services.memory_extraction import MemoryExtractionService
from ainovel.services.memory_validation import MemoryValidationError, MESSAGES
from ainovel.services.story_memory import digest


def latest_attempt(session, chunk_id):
    return session.scalar(select(MemoryExtractionAttempt).where(MemoryExtractionAttempt.chunk_id == chunk_id)
        .order_by(MemoryExtractionAttempt.created_at.desc(), MemoryExtractionAttempt.id.desc()))


def effective_result(session, chunk):
    if chunk.status in ('SUCCEEDED', 'REUSED'):
        return chunk.result
    if chunk.status != 'FAILED':
        return None
    attempt = latest_attempt(session, chunk.id)
    if attempt is None:
        return None
    repair = session.scalar(select(MemoryExtractionRepair).where(MemoryExtractionRepair.attempt_id == attempt.id))
    if (repair and repair.job_id == chunk.job_id and repair.chunk_id == chunk.id
            and repair.chunk_fingerprint == digest(chunk.snapshot)
            and repair.original_fingerprint == digest(attempt.rejected_result)
            and repair.result_fingerprint == digest(repair.result)):
        return deepcopy(repair.result)
    return None


class MemoryExtractionRepairService:
    def __init__(self, session):
        self.session = session
        self.tasks = MemoryExtractionService(session)

    def candidate(self, job_id, attempt_id):
        job = self.tasks.get(job_id)
        attempt = self.session.get(MemoryExtractionAttempt, attempt_id)
        chunk = self.session.get(MemoryExtractionChunk, attempt.chunk_id) if attempt else None
        if (chunk is None or chunk.job_id != job_id or job.status != 'PAUSED'
                or chunk.status != 'FAILED' or attempt.status != 'FAILED'
                or attempt.error_code not in set(MESSAGES) - {'memory_internal_error'}
                or not isinstance(attempt.rejected_result, dict)
                or latest_attempt(self.session, chunk.id).id != attempt.id
                or effective_result(self.session, chunk) is not None
                or self.session.get(ProjectLLMClaim, job.project_id) is not None
                or not self.tasks.current(job)):
            raise ValueError('候选已过期、已修订或当前状态不允许本地修订，请刷新检查')
        return job, chunk, attempt

    def preview(self, job_id: str, attempt_id: str, edited_result: dict) -> dict:
        from ainovel.services.memory_extraction_merge import validate_chunk_result
        job, chunk, attempt = self.candidate(job_id, attempt_id)
        encoded = json.dumps(edited_result, ensure_ascii=False, allow_nan=False)
        if not isinstance(edited_result, dict) or len(encoded.encode('utf-8')) > 262144:
            raise ValueError('候选必须是 JSON 对象，且不超过 256 KiB')
        after = json.loads(encoded)
        blockers = []
        try:
            validated = validate_chunk_result(chunk.snapshot, after)
            blockers = validated['unresolved'] + validated['conflicts']
        except MemoryValidationError as error:
            blockers = [f'{MESSAGES[error.code]} 第 {error.index + 1} 条记忆。' if error.index is not None else MESSAGES[error.code]]
        except (ValueError, TypeError, KeyError):
            blockers = ['候选字段或类型不符合记忆结构，请检查 JSON']
        value = dict(before=deepcopy(attempt.rejected_result), after=after, blockers=blockers)
        value['fingerprint'] = digest(dict(job=job_id, revision=job.revision, attempt=attempt_id,
            source=job.source_fingerprint, chunk=digest(chunk.snapshot), before=value['before'], after=after))
        return value

    def apply(self, job_id: str, attempt_id: str, expected_revision: int, expected_fingerprint: str,
              edited_result: dict, actor: str) -> str:
        job = self.tasks.lock(job_id)
        self.session.execute(update(NovelProject).where(NovelProject.id == job.project_id).values(title=NovelProject.title))
        self.session.expire_all()
        job, chunk, attempt = self.candidate(job_id, attempt_id)
        if job.revision != expected_revision:
            raise ValueError('任务版本已变化，请重新预览')
        preview = self.preview(job_id, attempt_id, edited_result)
        if preview['blockers'] or preview['fingerprint'] != expected_fingerprint:
            raise ValueError('仍有未解决问题或差异已过期，请重新预览')
        repair = MemoryExtractionRepair(id=str(uuid4()), job_id=job.id, chunk_id=chunk.id,
            attempt_id=attempt.id, result=preview['after'], original_fingerprint=digest(attempt.rejected_result),
            result_fingerprint=digest(preview['after']), source_fingerprint=job.source_fingerprint,
            chunk_fingerprint=digest(chunk.snapshot), actor=actor)
        self.session.add(repair)
        self.session.flush()
        job.revision += 1
        job.error_code = None
        job.status = 'NEEDS_REVIEW' if all(effective_result(self.session, c) is not None for c in self.tasks.chunks(job.id)) else 'PAUSED'
        for auth in self.session.scalars(select(MemoryExtractionAuthorization).where(
                MemoryExtractionAuthorization.job_id == job.id, MemoryExtractionAuthorization.status == 'ACTIVE')):
            auth.status = 'CLOSED'
        self.session.add(AuditEvent(id=str(uuid4()), project_id=job.project_id, entity_type='memory_extraction',
            entity_id=job.id, action='memory_extraction_locally_repaired', actor=actor,
            details=dict(repair_id=repair.id, attempt_id=attempt.id, before=repair.original_fingerprint,
                         after=repair.result_fingerprint, revision=job.revision)))
        self.session.commit()
        return repair.id
