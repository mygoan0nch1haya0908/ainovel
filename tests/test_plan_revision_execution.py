from sqlalchemy import select
from test_author_revision_sources import planned, draft_data
from test_workflow_web import ready_project, fake_provider, fake_registry, provider_registry, workflow
from ainovel.models import WorkflowStep, GenerationWorkflow, WorkflowArtifact
from ainovel.services.author_revisions import AuthorRevisionService
import pytest


def test_revision_request_contains_current_feedback_and_source(client, session, planned):
    service = AuthorRevisionService(session)
    draft = service.create_draft(planned.project_id, draft_data(planned), 'author')
    child = service.prepare(draft.id, 1, 'author', submission_token='context')
    step = session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id == child.id))
    request = client.app.state.orchestrator_factory()._build_request(step)
    assert request.input_payload['author_revision']['feedback'] == draft.feedback
    assert request.input_payload['author_revision']['source_plan'] == draft.source_snapshot['plan']
    assert '待修改素材' in request.system_prompt
    assert 'rejection_reason' not in request.input_payload['author_revision']


def test_revision_plan_requires_fresh_approval(client, session, planned, fake_provider):
    from ainovel.providers.contracts import ModelResponse
    service = AuthorRevisionService(session)
    draft = service.create_draft(planned.project_id, draft_data(planned), 'author')
    child = service.prepare(draft.id, 1, 'author', submission_token='approval')
    original = draft.source_snapshot['plan']
    revised = {**original, 'chapters': [{**original['chapters'][0], 'title': '修订后的第一章'}]}
    fake_provider._script.clear()
    fake_provider._script.append(ModelResponse(revised, None, 'revised-plan', 20, 30, 1))
    before = len(fake_provider.requests)
    client.app.state.orchestrator_factory().run_until_blocked(child.id)
    session.expire_all()
    assert session.get(GenerationWorkflow, child.id).status == 'AWAITING_PLAN_APPROVAL'
    assert len(fake_provider.requests) == before + 1
    assert fake_provider.requests[-1].input_payload['author_revision']['feedback'] == draft.feedback
    artifact = session.get(WorkflowArtifact, draft.source_snapshot['plan_artifact_id'])
    assert artifact.payload == original


def test_feedback_over_budget_stops_before_model_call(client, session, planned, fake_provider):
    from ainovel.models import WorkflowPromptSnapshot
    service = AuthorRevisionService(session)
    draft = service.create_draft(planned.project_id, draft_data(planned, feedback='修改意见'*4000), 'author')
    child = service.prepare(draft.id, 1, 'author', submission_token='overflow')
    snapshot = session.scalar(select(WorkflowPromptSnapshot).where(
        WorkflowPromptSnapshot.workflow_id == child.id, WorkflowPromptSnapshot.role == 'batch_planner'))
    snapshot.parameters = {**snapshot.parameters, 'max_input_tokens': 1000}
    session.commit()
    before = len(fake_provider.requests)
    client.app.state.orchestrator_factory().run_until_blocked(child.id)
    session.expire_all()
    assert session.get(GenerationWorkflow, child.id).status == 'PAUSED_CONTEXT_OVERFLOW'
    assert len(fake_provider.requests) == before
    assert len(service.get(draft.id).feedback) == 16000


def test_changed_baseline_after_prepare_blocks_model_call(client, session, planned, fake_provider):
    from ainovel.models import NovelProject
    service = AuthorRevisionService(session)
    draft = service.create_draft(planned.project_id, draft_data(planned), 'author')
    child = service.prepare(draft.id, 1, 'author', submission_token='stale-after')
    project = session.get(NovelProject, planned.project_id)
    project.next_official_chapter_number += 1
    session.commit()
    before = len(fake_provider.requests)
    client.app.state.orchestrator_factory().run_until_blocked(child.id)
    session.expire_all()
    assert session.get(GenerationWorkflow, child.id).status.startswith('PAUSED')
    assert len(fake_provider.requests) == before
