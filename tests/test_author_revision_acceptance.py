import pytest
from sqlalchemy import select
from test_content_revision_execution import demo, provider_registry, ready_project, candidate, content_draft
from ainovel.models import Chapter, GenerationWorkflow, NovelProject, WorkflowStep, WorkflowArtifact
from ainovel.services.author_revisions import AuthorRevisionService
from ainovel.services.batches import BatchService
from ainovel.services.workflows import WorkflowService


def test_revision_approval_advances_once_and_keeps_original(client, session, candidate):
    service = AuthorRevisionService(session)
    draft = content_draft(session, candidate)
    source_batch = candidate.candidate_batch_id
    child = service.prepare(draft.id, 1, 'author', submission_token='approve-revision')
    client.app.state.orchestrator_factory().run_until_blocked(child.id)
    session.expire_all()
    with pytest.raises(ValueError):
        BatchService(session).approve(source_batch, candidate.base_outline_version_id)
    BatchService(session).approve(child.candidate_batch_id, child.base_outline_version_id)
    WorkflowService(session).reconcile_batch_decision(child.id)
    assert service.sync(draft.id).status == 'APPROVED'
    assert session.get(NovelProject, child.project_id).next_official_chapter_number == 4
    assert [c.official_chapter_number for c in session.scalars(select(Chapter).where(
        Chapter.batch_id == child.candidate_batch_id).order_by(Chapter.ordinal))] == [1,2,3]
    with pytest.raises(ValueError):
        BatchService(session).approve(child.candidate_batch_id, child.base_outline_version_id)
    assert session.get(NovelProject, child.project_id).next_official_chapter_number == 4
    with pytest.raises(ValueError):
        service.source_view(child.project_id, child.id, child.candidate_batch_id)


def test_second_revision_uses_latest_body_and_valid_inherited_plan(client, session, candidate):
    service = AuthorRevisionService(session)
    first = content_draft(session, candidate)
    child = service.prepare(first.id, 1, 'author', submission_token='round-one')
    client.app.state.orchestrator_factory().run_until_blocked(child.id)
    session.expire_all()
    second = content_draft(session, child)
    assert second.parent_id == first.id
    next_child = service.prepare(second.id, 1, 'author', submission_token='round-two')
    client.app.state.orchestrator_factory().run_until_blocked(next_child.id)
    session.expire_all()
    assert next_child.status == 'AWAITING_CONTENT_APPROVAL'


def test_plot_stage_revision_does_not_advance_until_approval(client, session, ready_project, demo):
    from ainovel.services.stages import StageService
    from ainovel.models import StoryStage
    stages = StageService(session)
    stage = stages.create(ready_project.id, '调查线索并揭示真相')
    roadmap = stages.propose_roadmap(stage.id, 'author', 'fake', 'demo')
    stages.generate_roadmap(roadmap.id, demo)
    stages.approve_roadmap(stage.id, roadmap.id, 'author')
    started = stages.start_next_batch(stage.id, 'author', 'fake', 'demo')
    w = started.workflow
    client.app.state.orchestrator_factory().run_until_blocked(w.id)
    WorkflowService(session).approve_plan(w.id, 'author')
    client.app.state.orchestrator_factory().run_until_blocked(w.id)
    session.expire_all()
    assert w.status == 'AWAITING_CONTENT_APPROVAL'
    draft = content_draft(session, w)
    child = AuthorRevisionService(session).prepare(draft.id, 1, 'author', submission_token='same-slots')
    assert session.get(StoryStage, stage.id).confirmed_chapters == 0
    client.app.state.orchestrator_factory().run_until_blocked(child.id)
    session.expire_all()
    BatchService(session).approve(child.candidate_batch_id, child.base_outline_version_id)
    assert session.get(StoryStage, stage.id).confirmed_chapters == child.requested_chapters


def test_modified_approved_plan_cannot_inherit_old_approval(session, candidate):
    planning = session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id == candidate.id, WorkflowStep.kind == 'PLANNING'))
    plan = session.get(WorkflowArtifact, planning.active_artifact_id)
    plan.payload = {**plan.payload, 'chapters': [{**c, 'goal':'篡改已批准目标'} for c in plan.payload['chapters']]}
    session.commit()
    with pytest.raises(ValueError, match='approval|source|proof'):
        content_draft(session, candidate)
