"""Automatic maintenance is explicit, versioned and never dispatches on installation."""
import pytest
from sqlalchemy import select
from test_orchestrator import ready_project, session_factory, clock
from test_partial_approval_service import two_ready
from ainovel.models import WorkflowArtifact, WorkflowPromptSnapshot, ModelAttempt, AuditEvent
from ainovel.services.workflows import WorkflowService, DEFAULT_BUDGETS


def test_new_workflow_installs_character_schema_without_model_call(session, ready_project):
    from ainovel.services.writing_maintenance import maintenance_enabled
    w = WorkflowService(session).start(ready_project.id, 'fake', 'scripted', 1, DEFAULT_BUDGETS,
                                       automatic_maintenance=True)
    assert maintenance_enabled(session, w.id)
    snapshot = session.scalar(select(WorkflowPromptSnapshot).where(
        WorkflowPromptSnapshot.workflow_id == w.id,
        WorkflowPromptSnapshot.role == 'chapter_summarizer_characters'))
    assert 'character_observations' in snapshot.output_schema['required']
    assert session.query(ModelAttempt).count() == 0


def test_legacy_enable_is_idempotent_and_does_not_dispatch(session, two_ready):
    from ainovel.services.writing_maintenance import enable_maintenance, maintenance_enabled
    w = two_ready
    before = [(a.id, a.content_hash, a.payload) for a in session.scalars(
        select(WorkflowArtifact).where(WorkflowArtifact.workflow_id == w.id))]
    calls = session.query(ModelAttempt).count()
    assert not maintenance_enabled(session, w.id)
    first = enable_maintenance(session, w.id, w.revision, 'author')
    second = enable_maintenance(session, w.id, w.revision, 'author')
    assert first.id == second.id
    assert maintenance_enabled(session, w.id)
    assert session.query(ModelAttempt).count() == calls
    assert before == [(a.id, a.content_hash, a.payload) for a in session.scalars(
        select(WorkflowArtifact).where(WorkflowArtifact.workflow_id == w.id))]
    assert session.query(AuditEvent).filter_by(entity_id=w.id, action='writing_maintenance_enabled').count() == 1


def test_stale_enable_rejected(session, two_ready):
    from ainovel.services.writing_maintenance import enable_maintenance, maintenance_enabled
    with pytest.raises(ValueError):
        enable_maintenance(session, two_ready.id, two_ready.revision - 1, 'author')
    assert not maintenance_enabled(session, two_ready.id)


def test_new_workflow_summary_extracts_people_in_same_call(session, ready_project, session_factory, clock):
    from test_orchestrator import success_script, make_orchestrator, response
    from ainovel.providers.fake import FakeProvider
    from ainovel.models import CharacterObservationRecord
    w = WorkflowService(session, clock=clock).start(
        ready_project.id, 'fake', 'scripted', 1, DEFAULT_BUDGETS, automatic_maintenance=True)

    class CharacterProvider(FakeProvider):
        def generate(self, request):
            if request.metadata['agent_role'] == 'chapter_summarizer':
                # Use the exact frozen body reference supplied to the same summary call.
                source = request.input_payload['body_source']
                body = request.input_payload['chapter']['body']
                self.requests.append(request)
                return response({'summary': '摘要', 'state_delta': {}, 'character_observations': [{
                    'observation_key': 'person-1', 'name': body[:2], 'identity': '', 'entity_id': None,
                    'evidence': [{**source, 'source_type': 'chapter_draft', 'start': 0, 'end': 2, 'quote': body[:2]}]}]}, 3)
            return super().generate(request)

    provider = CharacterProvider(success_script(1)[:2])
    runner = make_orchestrator(session_factory, provider, clock)
    runner.advance(w.id)
    WorkflowService(session, clock=clock).approve_plan(w.id, 'author')
    runner.advance(w.id)
    runner.advance(w.id)
    session.expire_all()
    assert len(provider.requests) == 3  # plan, body, summary+characters; no fourth call
    assert session.query(CharacterObservationRecord).filter_by(workflow_id=w.id).count() == 1
