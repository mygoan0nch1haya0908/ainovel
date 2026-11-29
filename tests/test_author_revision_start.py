import pytest
from sqlalchemy import select, func
from test_author_revision_sources import planned, draft_data
from test_workflow_web import ready_project, fake_provider, fake_registry, provider_registry, workflow
from ainovel.models import AuthorRevision, GenerationWorkflow, NovelProject
from ainovel.services.author_revisions import AuthorRevisionService


def test_prepare_replay_returns_same_child(session, planned, fake_provider):
    service = AuthorRevisionService(session)
    draft = service.create_draft(planned.project_id, draft_data(planned), 'author')
    count = len(fake_provider.requests)
    child = service.prepare(draft.id, 1, 'author', submission_token='same-token')
    again = service.prepare(draft.id, 1, 'author', submission_token='same-token')
    assert child.id == again.id != planned.id
    assert session.get(NovelProject, planned.project_id).active_workflow_id == child.id
    assert session.get(GenerationWorkflow, planned.id).status == 'REJECTED'
    assert len(fake_provider.requests) == count


def test_prepare_rolls_back_source_rejection_on_create_failure(session, planned, monkeypatch):
    from ainovel.services.workflows import WorkflowService
    service = AuthorRevisionService(session)
    draft = service.create_draft(planned.project_id, draft_data(planned), 'author')
    def fail(*args, **kwargs):
        raise ValueError('test creation failure')
    monkeypatch.setattr(WorkflowService, '_start_in_transaction', fail)
    with pytest.raises(ValueError):
        service.prepare(draft.id, 1, 'author', submission_token='failure')
    session.expire_all()
    assert session.get(GenerationWorkflow, planned.id).status == 'AWAITING_PLAN_APPROVAL'
    assert session.get(NovelProject, planned.project_id).active_workflow_id == planned.id
    assert session.scalar(select(func.count()).select_from(GenerationWorkflow)) == 1
    assert session.get(AuthorRevision, draft.id).status == 'DRAFT'


def test_stale_baseline_and_late_approval_block_start(session, planned):
    from ainovel.services.workflows import WorkflowService
    service = AuthorRevisionService(session)
    draft = service.create_draft(planned.project_id, draft_data(planned), 'author')
    WorkflowService(session).approve_plan(planned.id, 'author')
    with pytest.raises(ValueError):
        service.prepare(draft.id, 1, 'author', submission_token='late')
    assert session.get(GenerationWorkflow, planned.id).status == 'GENERATING_CHAPTERS'


def test_run_receipt_is_single_use(session, planned):
    service = AuthorRevisionService(session)
    draft = service.create_draft(planned.project_id, draft_data(planned), 'author')
    child = service.prepare(draft.id, 1, 'author', submission_token='start')
    assert service.claim_run(draft.id, 'run-token', child.revision)
    assert not service.claim_run(draft.id, 'run-token', child.revision)
    with pytest.raises(ValueError):
        service.claim_run(draft.id, 'second-token', child.revision)


def test_changed_source_body_blocks_preparation(session, planned):
    from ainovel.models import WorkflowArtifact, WorkflowStep
    service = AuthorRevisionService(session)
    draft = service.create_draft(planned.project_id, draft_data(planned), 'author')
    step = session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id == planned.id))
    artifact = session.get(WorkflowArtifact, step.active_artifact_id)
    artifact.payload = {**artifact.payload, 'note': 'changed after author preview'}
    session.commit()
    with pytest.raises(ValueError, match='source changed'):
        service.prepare(draft.id, 1, 'author', submission_token='changed')
    assert session.get(GenerationWorkflow, planned.id).status == 'AWAITING_PLAN_APPROVAL'


def test_competing_drafts_cannot_reserve_two_children(session, planned):
    service = AuthorRevisionService(session)
    first = service.create_draft(planned.project_id, draft_data(planned), 'author')
    second = service.create_draft(planned.project_id, draft_data(planned), 'author')
    child = service.prepare(first.id, 1, 'author', submission_token='winner')
    with pytest.raises(ValueError):
        service.prepare(second.id, 1, 'author', submission_token='loser')
    assert session.get(NovelProject, planned.project_id).active_workflow_id == child.id
    assert session.scalar(select(func.count()).select_from(GenerationWorkflow)) == 2


def test_replay_with_different_token_is_rejected(session, planned):
    service = AuthorRevisionService(session)
    draft = service.create_draft(planned.project_id, draft_data(planned), 'author')
    service.prepare(draft.id, 1, 'author', submission_token='first')
    with pytest.raises(ValueError, match='another token'):
        service.prepare(draft.id, 1, 'author', submission_token='different')


def test_unresolved_model_claim_blocks_preparation(session, planned):
    from ainovel.models import ProjectLLMClaim
    service = AuthorRevisionService(session)
    draft = service.create_draft(planned.project_id, draft_data(planned), 'author')
    session.add(ProjectLLMClaim(project_id=planned.project_id, owner_id='unresolved-call'))
    session.commit()
    with pytest.raises(ValueError, match='model request'):
        service.prepare(draft.id, 1, 'author', submission_token='busy')
    assert session.get(GenerationWorkflow, planned.id).status == 'AWAITING_PLAN_APPROVAL'


def test_uncertain_run_requires_explicit_reconciliation(session, planned):
    service = AuthorRevisionService(session)
    draft = service.create_draft(planned.project_id, draft_data(planned), 'author')
    child = service.prepare(draft.id, 1, 'author', submission_token='uncertain')
    service.claim_run(draft.id, 'lost-response', child.revision)
    service.finish_run(draft.id, 'lost-response', uncertain=True)
    with pytest.raises(ValueError):
        service.claim_run(draft.id, 'retry-too-early', child.revision)
    service.reconcile_run(draft.id, 'author', confirmed=True)
    assert service.claim_run(draft.id, 'author-retry', child.revision)


def test_expired_old_receipt_can_recover_without_dispatch(session, planned, fake_provider):
    from datetime import timedelta, datetime, timezone
    from ainovel.models import AuthorRevisionRun, WorkflowStep
    from ainovel.services.workflows import WorkflowService, EXECUTABLE_WORKFLOW_STATUSES
    from ainovel.services.project_llm_guard import PROCESS_STARTED
    service = AuthorRevisionService(session)
    draft = service.create_draft(planned.project_id, draft_data(planned), 'author')
    child = service.prepare(draft.id, 1, 'author', submission_token='crash')
    service.claim_run(draft.id, 'crashed-run', child.revision)
    claim = WorkflowService(session).claim_step(child.id, EXECUTABLE_WORKFLOW_STATUSES, 'dead-worker')
    receipt = session.scalar(select(AuthorRevisionRun).where(AuthorRevisionRun.revision_id == draft.id))
    receipt.started_at = PROCESS_STARTED - timedelta(minutes=5)
    step = session.get(WorkflowStep, claim.id)
    step.lease_expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    session.commit()
    before = len(fake_provider.requests)
    service.reconcile_run(draft.id, 'author', confirmed=True)
    assert session.get(WorkflowStep, claim.id).status == 'PENDING'
    assert len(fake_provider.requests) == before
    assert service.claim_run(draft.id, 'explicit-restart', child.revision)


def test_two_sessions_approval_and_preparation_have_one_winner(client, session, planned):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from ainovel.services.workflows import WorkflowService
    draft = AuthorRevisionService(session).create_draft(planned.project_id, draft_data(planned), 'author')
    draft_id, source_id = draft.id, planned.id
    session.rollback()
    barrier = Barrier(2)
    def compete(prepare):
        with client.app.state.session_factory() as other:
            barrier.wait(timeout=10)
            try:
                if prepare:
                    AuthorRevisionService(other).prepare(draft_id, 1, 'author', submission_token='race')
                else:
                    WorkflowService(other).approve_plan(source_id, 'author')
                return True
            except ValueError:
                other.rollback()
                return False
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(compete, True), pool.submit(compete, False)
        assert sorted([first.result(timeout=20), second.result(timeout=20)]) == [False, True]
    session.expire_all()
    project = session.get(NovelProject, planned.project_id)
    active = session.get(GenerationWorkflow, project.active_workflow_id)
    assert active.status in {'PLANNING','GENERATING_CHAPTERS'}
