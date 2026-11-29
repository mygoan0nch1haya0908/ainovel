from copy import deepcopy
import pytest
from sqlalchemy import select
from test_orchestrator import ready_project, session_factory, clock, response, make_orchestrator
from test_partial_approval_service import two_ready
from ainovel.models import WorkflowArtifact, WorkflowStep, ModelAttempt
from ainovel.providers.fake import FakeProvider
from ainovel.providers.contracts import ProviderTimeout


def old_artifacts(session, workflow_id):
    return [(a.id, a.content_hash, deepcopy(a.payload)) for a in session.scalars(
        select(WorkflowArtifact).where(WorkflowArtifact.workflow_id == workflow_id,
                                      WorkflowArtifact.kind != 'character_extraction').order_by(WorkflowArtifact.id))]


def test_backfill_serial_and_preserves_old_artifacts(session, two_ready, session_factory, clock):
    from ainovel.services.character_backfill import CharacterBackfillService
    w = two_ready
    original = (w.status, w.current_position)
    before = old_artifacts(session, w.id)
    service = CharacterBackfillService(session)
    job = service.prepare(w.id, [1, 2], w.revision, 'author')
    provider = FakeProvider([response({'character_observations': []}, 100),
                             response({'character_observations': []}, 101)])
    make_orchestrator(session_factory, provider, clock).run_until_blocked(w.id)
    session.expire_all()
    assert job.status == 'COMPLETED'
    assert len(provider.requests) == 2
    assert all(r.timeout_seconds == 600 for r in provider.requests)
    assert (w.status, w.current_position) == original
    assert old_artifacts(session, w.id) == before
    again = service.prepare(w.id, [1, 2], w.revision, 'author')
    assert again.id == job.id
    make_orchestrator(session_factory, provider, clock).run_until_blocked(w.id)
    assert len(provider.requests) == 2


def test_failed_backfill_stops_before_second_chapter(session, two_ready, session_factory, clock):
    from ainovel.services.character_backfill import CharacterBackfillService
    w = two_ready
    original = (w.status, w.current_position)
    job = CharacterBackfillService(session).prepare(w.id, [1, 2], w.revision, 'author')
    provider = FakeProvider([ProviderTimeout('offline timeout')])
    runner = make_orchestrator(session_factory, provider, clock)
    runner.run_until_blocked(w.id)
    session.expire_all()
    assert job.status == 'FAILED'
    assert (w.status, w.current_position) == original
    runner.run_until_blocked(w.id)
    assert len(provider.requests) == 1


def test_stale_backfill_authorization_never_creates_a_step(session, two_ready):
    from ainovel.services.character_backfill import CharacterBackfillService
    before = session.query(WorkflowStep).count()
    with pytest.raises(ValueError):
        CharacterBackfillService(session).prepare(two_ready.id, [1], two_ready.revision - 1, 'author')
    assert session.query(WorkflowStep).count() == before


def test_backfill_records_people_without_replacing_summary(session, two_ready, session_factory, clock):
    from ainovel.services.character_backfill import CharacterBackfillService
    from ainovel.models import CharacterObservationRecord
    w = two_ready
    before = old_artifacts(session, w.id)
    CharacterBackfillService(session).prepare(w.id, [1], w.revision, 'author')

    class Extractor(FakeProvider):
        def generate(self, request):
            self.requests.append(request)
            text = request.input_payload['chapter']['body'][:2]
            return response({'character_observations': [{'observation_key': 'p1', 'name': text,
                'identity': '', 'entity_id': None, 'evidence': [{**request.input_payload['body_source'],
                    'source_type': 'chapter_draft', 'start': 0, 'end': 2, 'quote': text}]}]}, 100)
    provider = Extractor([])
    make_orchestrator(session_factory, provider, clock).run_until_blocked(w.id)
    session.expire_all()
    person = session.query(CharacterObservationRecord).one()
    assert person.ordinal == 1 and person.status == 'CANDIDATE'
    assert session.get(WorkflowArtifact, person.summary_id).kind == 'character_extraction'
    assert old_artifacts(session, w.id) == before


def test_changed_body_rejects_extraction_but_preserves_usage(session, two_ready, session_factory, clock):
    from ainovel.services.character_backfill import CharacterBackfillService
    from ainovel.models import CharacterObservationRecord
    w = two_ready
    job = CharacterBackfillService(session).prepare(w.id, [1], w.revision, 'author')

    class ChangedBody(FakeProvider):
        def generate(self, request):
            with session_factory() as change:
                body = change.get(WorkflowArtifact, request.input_payload['body_source']['source_id'])
                body.payload = {**body.payload, 'body': body.payload['body'] + '变更'}
                change.commit()
            return super().generate(request)
    provider = ChangedBody([response({'character_observations': []}, 100, input_tokens=111, output_tokens=22)])
    make_orchestrator(session_factory, provider, clock).run_until_blocked(w.id)
    session.expire_all()
    assert job.status == 'FAILED'
    assert session.query(CharacterObservationRecord).count() == 0
    attempt = session.scalar(select(ModelAttempt).join(WorkflowStep).where(
        WorkflowStep.workflow_id == w.id, WorkflowStep.kind == 'EXTRACTING_CHARACTERS'))
    assert attempt.status == 'FAILED' and (attempt.input_tokens, attempt.output_tokens) == (111, 22)


def test_backfill_budget_exhaustion_does_not_send_or_stick_active(session, two_ready, session_factory, clock):
    from ainovel.services.character_backfill import CharacterBackfillService
    w = two_ready
    w.model_call_limit = w.model_calls_used
    session.commit()
    job = CharacterBackfillService(session).prepare(w.id, [1], w.revision, 'author')
    provider = FakeProvider([])
    make_orchestrator(session_factory, provider, clock).run_until_blocked(w.id)
    session.expire_all()
    assert not provider.requests and job.status == 'FAILED'


def test_duplicate_backfill_authorization_is_rejected(session, two_ready):
    from ainovel.services.character_backfill import CharacterBackfillService
    service = CharacterBackfillService(session)
    revision = two_ready.revision
    job = service.prepare(two_ready.id, [1], revision, 'author')
    with pytest.raises(ValueError):
        service.prepare(two_ready.id, [1], revision, 'author')
    session.refresh(job)
    assert job.status == 'ACTIVE'


def test_lost_project_ownership_retains_returned_usage_without_memory(session, two_ready, session_factory, clock):
    from ainovel.services.character_backfill import CharacterBackfillService
    from ainovel.models import CharacterObservationRecord, NovelProject
    w = two_ready
    job = CharacterBackfillService(session).prepare(w.id, [1], w.revision, 'author')

    class LostOwnership(FakeProvider):
        def generate(self, request):
            with session_factory() as change:
                project = change.get(NovelProject, w.project_id)
                project.active_workflow_id = None
                change.commit()
            return super().generate(request)
    provider = LostOwnership([response({'character_observations': []}, 100, input_tokens=111, output_tokens=22)])
    result = make_orchestrator(session_factory, provider, clock).run_until_blocked(w.id)
    session.expire_all()
    assert result.status == 'PAUSED_STALE_VERSION'
    assert job.status == 'FAILED'
    assert session.query(CharacterObservationRecord).count() == 0
    attempt = session.scalar(select(ModelAttempt).join(WorkflowStep).where(
        WorkflowStep.workflow_id == w.id, WorkflowStep.kind == 'EXTRACTING_CHARACTERS'))
    assert attempt.status == 'FAILED' and (attempt.input_tokens, attempt.output_tokens) == (111, 22)
    assert session.get(NovelProject, w.project_id).active_workflow_id is None
