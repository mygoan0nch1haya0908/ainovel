from copy import deepcopy
from uuid import uuid4
import pytest
from sqlalchemy import select
from test_orchestrator import ready_project
from test_memory_extraction_execution import extraction_fixture, ExtractionProvider
from ainovel.models import MemoryExtractionAttempt, MemoryCardVersion


def failed_candidate(session, project):
    service, job, auth = extraction_fixture(session, project)
    class Invalid(ExtractionProvider):
        def generate(self, request):
            response = super().generate(request)
            response.structured['entries'][0]['kind'] = 'fact'
            return response
    provider = Invalid()
    service.run_next(job.id, auth, provider)
    attempt = session.scalar(select(MemoryExtractionAttempt).where(
        MemoryExtractionAttempt.chunk_id == service.chunks(job.id)[0].id))
    edited = deepcopy(attempt.rejected_result)
    edited['entries'][0]['scope'] = 'global'
    return service, job, attempt, edited, provider


def test_repair_keeps_evidence_no_calls_and_not_cached(session, ready_project):
    from ainovel.services.memory_extraction_repair import MemoryExtractionRepairService, effective_result
    service, job, a, edited, provider = failed_candidate(session, ready_project)
    original = deepcopy(a.rejected_result)
    repair = MemoryExtractionRepairService(session)
    preview = repair.preview(job.id, a.id, edited)
    revision = job.revision
    ident = repair.apply(job.id, a.id, revision, preview['fingerprint'], edited, 'author')
    assert ident and len(provider.requests) == 1
    session.refresh(a)
    assert a.status == 'FAILED' and a.error_code == 'memory_scope_missing'
    assert a.rejected_result == original and (a.input_tokens, a.output_tokens) == (100, 50)
    chunk = service.chunks(job.id)[0]
    assert chunk.status == 'FAILED' and chunk.result is None
    assert effective_result(session, chunk)['entries'][0]['scope'] == 'global'
    with pytest.raises(ValueError):
        repair.apply(job.id, a.id, revision, preview['fingerprint'], edited, 'author')
    assert session.scalar(select(MemoryCardVersion)) is None
    new = service.prepare(job.project_id, job.model_profile_version_id, None, [], 'author')
    assert service.chunks(new.id)[0].status == 'PENDING'
    auth = str(uuid4())
    service.authorize(job.id, job.revision, auth, 'author')
    good = ExtractionProvider()
    for _ in range(8):
        service.run_next(job.id, auth, good)
    assert job.status == 'NEEDS_REVIEW' and len(good.requests) == 8
    assert good.requests[0].input_payload['source'] != provider.requests[0].input_payload['source']
    from ainovel.services.memory_extraction_merge import MemoryExtractionMergeService
    assert not MemoryExtractionMergeService(session).preview(job.id)['blockers']


@pytest.mark.parametrize('change', ['RUNNING','CANCELLED','MERGED','revision','source','latest','claim','scope','reference','locked','fingerprint'])
def test_repair_rejects_unsafe_or_stale_submissions(session, ready_project, change):
    from ainovel.services.memory_extraction_repair import MemoryExtractionRepairService
    from ainovel.models import ProjectLLMClaim
    from ainovel.services.projects import ProjectService
    service, job, a, edited, _ = failed_candidate(session, ready_project)
    repair = MemoryExtractionRepairService(session)
    p = repair.preview(job.id, a.id, edited)
    rev = job.revision
    if change in ('RUNNING','CANCELLED','MERGED'): job.status = change
    if change == 'revision': job.revision += 1
    if change == 'source': ProjectService(session).add_constitution(job.project_id, {'rule':'changed'}, True)
    if change == 'latest':
        chunk = service.chunks(job.id)[0]
        from ainovel.models import MemoryExtractionAuthorization
        other_auth = str(uuid4())
        session.add(MemoryExtractionAuthorization(id=other_auth, job_id=job.id, job_revision=rev))
        session.flush()
        session.add(MemoryExtractionAttempt(id=str(uuid4()), chunk_id=chunk.id,
            authorization_id=other_auth, status='FAILED', error_code='memory_scope_missing'))
    if change == 'claim': session.add(ProjectLLMClaim(project_id=job.project_id, owner_id='other'))
    if change == 'scope': edited['entries'][0]['scope'] = 'local'
    if change == 'reference': edited['entries'][0]['references'][0]['source_id'] = 'forged'
    if change == 'locked':
        chunk = service.chunks(job.id)[0]
        s = deepcopy(chunk.snapshot)
        s['request']['input_payload']['existing_entries'] = [dict(entry_id='locked', author_locked=True)]
        chunk.snapshot = s
        edited['entries'][0]['replaces_entry_id'] = 'locked'
    if change == 'fingerprint': p['fingerprint'] = 'forged'
    session.commit()
    with pytest.raises(ValueError):
        repair.apply(job.id, a.id, rev, p['fingerprint'], edited, 'author')
    assert a.rejected_result['entries'][0].get('scope') is None


def test_invalid_candidate_shows_blocker_without_import(session, ready_project):
    from ainovel.services.memory_extraction_repair import MemoryExtractionRepairService
    service, job, a, edited, _ = failed_candidate(session, ready_project)
    edited['unresolved'] = ['needs author']
    p = MemoryExtractionRepairService(session).preview(job.id, a.id, edited)
    assert 'needs author' in p['blockers']
    with pytest.raises(ValueError):
        MemoryExtractionRepairService(session).apply(job.id, a.id, job.revision, p['fingerprint'], edited, 'author')
