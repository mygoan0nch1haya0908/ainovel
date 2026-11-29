from copy import deepcopy
from dataclasses import replace
import pytest
from sqlalchemy import select
from test_workflow_web import ready_project
from ainovel.providers.demo import DemoFakeProvider
from ainovel.providers.registry import ProviderRegistry
from ainovel.services.workflows import WorkflowService, DEFAULT_BUDGETS
from ainovel.services.author_revisions import AuthorRevisionService
from ainovel.agents.revision_contracts import RevisionDraftInput
from ainovel.models import Chapter, GenerationWorkflow, PlanDecision


class RevisionDemo(DemoFakeProvider):
    def __init__(self):
        self.requests = []
        self.reject_review = False

    def generate(self, request):
        self.requests.append(deepcopy(request))
        response = super().generate(request)
        if request.metadata['agent_role'] == 'batch_reviewer' and self.reject_review:
            return replace(response, structured={'passed':False, 'issues':['第二章与改后的第一章承接冲突，需要作者扩大范围'], 'evidence_queries':[]})
        if request.metadata['agent_role'] == 'chapter_writer' and request.input_payload.get('author_revision'):
            response = replace(response, structured={**response.structured,
                'body': response.structured['body'][:-1] + '改'})
        return response


@pytest.fixture
def demo():
    return RevisionDemo()


@pytest.fixture
def provider_registry(demo):
    return ProviderRegistry({'fake': lambda: demo})


@pytest.fixture(params=[1, 2])
def candidate(client, session, ready_project, request):
    service = WorkflowService(session)
    w = service.start(ready_project.id, 'fake', 'demo', 3, DEFAULT_BUDGETS, generation_version=request.param)
    client.app.state.orchestrator_factory().run_until_blocked(w.id)
    service.approve_plan(w.id, 'author')
    client.app.state.orchestrator_factory().run_until_blocked(w.id)
    session.expire_all()
    assert w.status == 'AWAITING_CONTENT_APPROVAL'
    return w


def content_draft(session, source, changes_plan=False):
    return AuthorRevisionService(session).create_draft(source.project_id, RevisionDraftInput(
        kind='content', source_workflow_id=source.id, source_batch_id=source.candidate_batch_id,
        chapter_ordinals=[1], feedback='保留目标，加强第一章的对话', changes_plan=changes_plan), 'author')


def test_selected_revision_reuses_other_chapters(client, session, candidate, demo):
    service = AuthorRevisionService(session)
    draft = content_draft(session, candidate)
    old = {c.ordinal: c.body for c in session.scalars(select(Chapter).where(Chapter.batch_id == candidate.candidate_batch_id))}
    before = len(demo.requests)
    child = service.prepare(draft.id, 1, 'author', submission_token='content')
    assert session.scalar(select(PlanDecision.id).where(PlanDecision.workflow_id == child.id, PlanDecision.decision == 'approved')) is None
    client.app.state.orchestrator_factory().run_until_blocked(child.id)
    session.expire_all()
    assert child.status == 'AWAITING_CONTENT_APPROVAL'
    calls = demo.requests[before:]
    assert [r.input_payload['ordinal'] for r in calls if r.metadata['agent_role'] == 'chapter_writer'] == [1]
    assert any(r.metadata['agent_role'] == 'batch_reviewer' for r in calls)
    new = {c.ordinal: c.body for c in session.scalars(select(Chapter).where(Chapter.batch_id == child.candidate_batch_id))}
    assert new[1] != old[1]
    assert new[2] == old[2] and new[3] == old[3]
    assert {c.ordinal:c.body for c in session.scalars(select(Chapter).where(Chapter.batch_id == candidate.candidate_batch_id))} == old


def test_content_plan_change_requires_new_plan(client, session, candidate, demo):
    draft = content_draft(session, candidate, True)
    child = AuthorRevisionService(session).prepare(draft.id, 1, 'author', submission_token='replan')
    before = len(demo.requests)
    client.app.state.orchestrator_factory().run_until_blocked(child.id)
    session.expire_all()
    assert child.status == 'AWAITING_PLAN_APPROVAL'
    assert [r.metadata['agent_role'] for r in demo.requests[before:]] == ['batch_planner']


def test_unselected_modified_source_blocked_before_handoff(session, candidate, demo):
    from ainovel.models import WritingBatch
    chapter = session.scalar(select(Chapter).where(Chapter.batch_id == candidate.candidate_batch_id, Chapter.ordinal == 2))
    chapter.body = chapter.body[:-1] + '异'
    session.commit()
    draft = content_draft(session, candidate)
    count = len(demo.requests)
    with pytest.raises(ValueError, match='reuse|artifact'):
        AuthorRevisionService(session).prepare(draft.id, 1, 'author', submission_token='changed-unselected')
    assert session.get(WritingBatch, candidate.candidate_batch_id).status == 'ready_for_review'
    assert len(demo.requests) == count


def test_unchanged_neighbor_conflict_pauses_without_expanding_scope(client, session, candidate, demo):
    service = AuthorRevisionService(session)
    draft = content_draft(session, candidate)
    old_second = session.scalar(select(Chapter.body).where(Chapter.batch_id == candidate.candidate_batch_id, Chapter.ordinal == 2))
    child = service.prepare(draft.id, 1, 'author', submission_token='conflict')
    demo.reject_review = True
    client.app.state.orchestrator_factory().run_until_blocked(child.id)
    session.expire_all()
    assert child.status == 'PAUSED_REVIEW'
    assert child.candidate_batch_id is None
    assert session.scalar(select(Chapter.body).where(Chapter.batch_id == candidate.candidate_batch_id, Chapter.ordinal == 2)) == old_second
    assert not list(session.scalars(select(Chapter.id).where(Chapter.official_chapter_number.is_not(None))))
    from ainovel.services.revision_diff import revision_diff
    assert revision_diff(session, draft.id)['items'][0]['after'] is not None
