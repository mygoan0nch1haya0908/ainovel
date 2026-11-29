import pytest
from sqlalchemy import select
from test_orchestrator import ready_project, session_factory, clock, make_orchestrator, response
from test_plot_point_stages import proposed_plot, plot_plan
from test_workflow_web import csrf
from ainovel.models import GenerationWorkflow, WorkflowStep, WorkflowArtifact, ModelAttempt
from ainovel.providers.fake import FakeProvider
from ainovel.providers.diagnostics import ResponseFailure, FailureReason
from ainovel.services.workflows import WorkflowService


def exhausted(session, project, session_factory, clock):
    stages, stage, version = proposed_plot(session, project)
    stages.approve_roadmap(stage.id, version.id, 'author')
    w = stages.start_next_batch(stage.id, 'author', 'fake', 'demo', 2).workflow
    # Exhaust finite format retries; length truncation now pauses after one call.
    p = FakeProvider([response(plot_plan(), 1), ResponseFailure(FailureReason.SCHEMA), ResponseFailure(FailureReason.SCHEMA)])
    orch = make_orchestrator(session_factory, p, clock)
    orch.advance(w.id)
    WorkflowService(session, clock=clock).approve_plan(w.id, 'author')
    orch.advance(w.id); orch.advance(w.id)
    session.expire_all()
    assert w.status == 'PAUSED_ATTEMPTS'
    return w


def test_authorized_retry_preserves_plan_history_and_stops_after_one_failure(session, ready_project, session_factory, clock):
    from ainovel.services.chapter_retry import authorize_chapter_retry
    w = exhausted(session, ready_project, session_factory, clock)
    plan = session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.workflow_id == w.id, WorkflowArtifact.kind == 'batch_plan'))
    before = (plan.id, plan.content_hash, w.total_output_token_limit, w.model_calls_used)
    revision = w.revision
    authorize_chapter_retry(session, w.id, revision, 'author', clock=clock)
    with pytest.raises(ValueError):
        authorize_chapter_retry(session, w.id, revision, 'author', clock=clock)
    p = FakeProvider([ResponseFailure(FailureReason.TRUNCATED)])
    result = make_orchestrator(session_factory, p, clock).run_until_blocked(w.id)
    assert result.status == 'PAUSED_ATTEMPTS'
    assert len(p.requests) == 1
    session.expire_all()
    assert (plan.id, plan.content_hash, w.total_output_token_limit) == before[:3]
    assert w.model_calls_used == before[3] + 1
    step = session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id == w.id, WorkflowStep.kind == 'WRITING', WorkflowStep.ordinal == 1))
    assert step.attempt_count == 3 and step.protocol_failure_count == 3
    assert session.query(ModelAttempt).filter_by(step_id=step.id).count() == 3


@pytest.mark.parametrize('change', ['budget', 'plan', 'stage', 'revision'])
def test_retry_refuses_invalid_baseline_or_budget(session, ready_project, session_factory, clock, change):
    from ainovel.services.chapter_retry import authorize_chapter_retry
    w = exhausted(session, ready_project, session_factory, clock)
    revision = w.revision
    if change == 'budget': w.model_call_limit = w.model_calls_used
    if change == 'plan':
        plan = session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.workflow_id == w.id, WorkflowArtifact.kind == 'batch_plan'))
        plan.content_hash = 'tampered'
    if change == 'stage': ready_project.official_outline_version_id = None
    if change == 'revision': revision -= 1
    session.commit()
    with pytest.raises(ValueError): authorize_chapter_retry(session, w.id, revision, 'author', clock=clock)
    session.rollback();session.expire_all()
    assert w.status == 'PAUSED_ATTEMPTS'


def test_retry_web_requires_consent_and_replay_does_not_dispatch(client, session, ready_project, session_factory, clock):
    w = exhausted(session, ready_project, session_factory, clock)
    p = FakeProvider([response({'title':'第一章','body':'甲'*5200}, 4)])
    client.app.state.orchestrator_factory = lambda: make_orchestrator(session_factory, p, clock)
    path = f'/workflows/{w.id}'
    token = csrf(client, path)
    data = dict(csrf_token=token, expected_revision=w.revision)
    assert client.post(path+'/retry-chapter', data=data).status_code == 422
    assert p.requests == []
    data['provider_consent'] = 'yes'
    r = client.post(path+'/retry-chapter', data=data, follow_redirects=False)
    assert r.status_code == 303
    assert len(p.requests) == 1
    assert client.post(path+'/retry-chapter', data=data).status_code == 422
    assert len(p.requests) == 1
    session.expire_all()
    assert session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id == w.id, WorkflowStep.kind == 'VALIDATING_CHAPTER', WorkflowStep.ordinal == 1)).attempt_count == 0


def test_retry_grant_survives_restart_but_success_stops_normal_loop(session, ready_project, session_factory, clock):
    from ainovel.services.chapter_retry import authorize_chapter_retry
    w = exhausted(session, ready_project, session_factory, clock)
    authorize_chapter_retry(session, w.id, w.revision, 'author', clock=clock)
    p = FakeProvider([response({'title':'第一章','body':'甲'*5200}, 4)])
    orch = make_orchestrator(session_factory, p, clock)
    assert orch.run_until_blocked(w.id).status == 'PAUSED_AUTHOR_CONFIRMATION'
    assert orch.run_until_blocked(w.id).status == 'PAUSED_AUTHOR_CONFIRMATION'
    assert len(p.requests) == 1
    session.expire_all()
    service = WorkflowService(session, clock=clock)
    assert service.can_resume(w.id)
    service.resume(w.id)
    session.expire_all()
    assert w.status == 'GENERATING_CHAPTERS'


def test_unconsumed_grant_resumes_after_context_preflight_pause(session, ready_project, session_factory, clock):
    from ainovel.services.chapter_retry import authorize_chapter_retry
    from ainovel.context import RequiredContextOverflow
    w = exhausted(session, ready_project, session_factory, clock)
    authorize_chapter_retry(session, w.id, w.revision, 'author', clock=clock)
    service = WorkflowService(session, clock=clock)
    step = service.claim_step(w.id, {'GENERATING_CHAPTERS'}, 'preflight-test')
    service.pause_context_overflow(step.id, 'preflight-test', RequiredContextOverflow('request', 100, 1), claim_revision=step.revision)
    assert service.can_resume(w.id)
    service.resume(w.id)
    p = FakeProvider([ResponseFailure(FailureReason.TRUNCATED)])
    assert make_orchestrator(session_factory, p, clock).run_until_blocked(w.id).status == 'PAUSED_ATTEMPTS'
    assert len(p.requests) == 1
