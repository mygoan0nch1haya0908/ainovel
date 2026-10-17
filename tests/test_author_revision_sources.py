import pytest
from sqlalchemy import select
from test_workflow_web import ready_project, fake_provider, fake_registry, provider_registry, workflow
from ainovel.models import WorkflowArtifact, GenerationWorkflow
from ainovel.services.workflows import WorkflowService


@pytest.fixture
def planned(client, session, workflow):
    client.app.state.orchestrator_factory().run_until_blocked(workflow.id)
    session.expire_all()
    return session.get(GenerationWorkflow, workflow.id)


def draft_data(workflow, **changes):
    from ainovel.agents.revision_contracts import RevisionDraftInput
    return RevisionDraftInput(**dict(dict(kind='plan', source_workflow_id=workflow.id,
        source_batch_id=None, chapter_ordinals=[], feedback='降低第一章信息密度', changes_plan=True), **changes))


def test_rejected_source_prefills_only_own_reason(session, planned, fake_provider):
    from ainovel.services.author_revisions import AuthorRevisionService
    WorkflowService(session).reject_plan(planned.id, '保留结局，降低信息密度', 'author')
    service = AuthorRevisionService(session)
    view = service.source_view(planned.project_id, planned.id, None)
    assert view.rejection_reason == '保留结局，降低信息密度'
    assert view.plan['chapters'][0]['title'] == '第一章'
    count = len(fake_provider.requests)
    draft = service.create_draft(planned.project_id, draft_data(planned), 'author')
    assert draft.status == 'DRAFT'
    assert len(fake_provider.requests) == count
    assert session.get(GenerationWorkflow, planned.id).status == 'REJECTED'


def test_pending_draft_preserves_source_and_rejects_wrong_project(session, planned):
    from ainovel.services.author_revisions import AuthorRevisionService
    service = AuthorRevisionService(session)
    hashes = list(session.scalars(select(WorkflowArtifact.content_hash)))
    service.create_draft(planned.project_id, draft_data(planned), 'author')
    assert session.get(GenerationWorkflow, planned.id).status == 'AWAITING_PLAN_APPROVAL'
    assert list(session.scalars(select(WorkflowArtifact.content_hash))) == hashes
    with pytest.raises(ValueError):
        service.create_draft('wrong-project', draft_data(planned), 'author')


@pytest.mark.parametrize('changes', [dict(feedback=' '), dict(feedback='甲'*16001),
    dict(chapter_ordinals=[1,1]), dict(chapter_ordinals=[1,2,3,4,5,6]), dict(kind='unknown')])
def test_invalid_draft_input_rejected(planned, changes):
    with pytest.raises(ValueError):
        draft_data(planned, **changes)


def test_missing_source_content_is_not_fabricated(session, planned):
    from ainovel.services.author_revisions import AuthorRevisionService
    from ainovel.services.projects import ProjectService
    from ainovel.services.workflows import DEFAULT_BUDGETS
    WorkflowService(session).reject_plan(planned.id, '修改', 'author')
    empty = WorkflowService(session).start(planned.project_id, 'fake', 'scripted', 1, DEFAULT_BUDGETS)
    with pytest.raises(ValueError, match='source'):
        AuthorRevisionService(session).source_view(planned.project_id, empty.id, None)


def test_changed_constitution_before_draft_does_not_rebase_old_plan(session, planned):
    from ainovel.services.author_revisions import AuthorRevisionService
    from ainovel.services.projects import ProjectService
    WorkflowService(session).reject_plan(planned.id, '调整', 'author')
    ProjectService(session).add_constitution(planned.project_id, {'world':'完全不同的新世界'}, author_approved=True)
    with pytest.raises(ValueError, match='stale|historical'):
        AuthorRevisionService(session).create_draft(planned.project_id, draft_data(planned), 'author')
