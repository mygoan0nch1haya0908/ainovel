from copy import deepcopy
import pytest
from sqlalchemy import select
from test_orchestrator import ready_project, session_factory, clock, make_orchestrator, response
from test_draft_repair import v2_plan_payload, body_with_evidence
from test_workflow_web import csrf
from ainovel.models import WorkflowArtifact, WorkflowStep, ChapterDraftRepair, Chapter
from ainovel.providers.fake import FakeProvider
from ainovel.providers.diagnostics import ResponseFailure, FailureReason
from ainovel.services.workflows import WorkflowService, DEFAULT_BUDGETS


def test_exhausted_writer_keeps_both_actions(client, session, ready_project, session_factory, clock):
    from test_chapter_retry import exhausted
    w = exhausted(session, ready_project, session_factory, clock)
    page = client.get(f'/workflows/{w.id}').text
    assert f'action="/workflows/{w.id}/continue-generation"' in page
    assert f'action="/workflows/{w.id}/retry-chapter"' in page


def test_exhausted_writer_after_partial_approval_keeps_both_scopes(client, session, ready_project, session_factory, clock):
    from ainovel.services.partial_approval import PartialApprovalService

    plan = v2_plan_payload()
    plan['chapters'].append({**plan['chapters'][0], 'ordinal': 2})
    service = WorkflowService(session, clock=clock)
    w = service.start(ready_project.id, 'fake', 'scripted', 2, DEFAULT_BUDGETS,
                      generation_version=2, automatic_maintenance=False)
    provider = FakeProvider([
        response(plan, 1), response({'title': '第一章', 'body': body_with_evidence(5200)}, 2),
        response(coverage(), 3), response({'summary': '第一章摘要', 'state_delta': {}}, 4),
        ResponseFailure(FailureReason.SCHEMA), ResponseFailure(FailureReason.SCHEMA),
        response({'passed': True, 'issues': [], 'evidence_queries': []}, 7),
    ])
    orchestrator = make_orchestrator(session_factory, provider, clock)
    orchestrator.advance(w.id)
    service.approve_plan(w.id, 'author')
    orchestrator.run_until_blocked(w.id)
    session.expire_all()
    partial = PartialApprovalService(session)
    segment = partial.prepare(w.id, 1, w.revision, 'author')
    partial.start_review(segment.id, segment.revision, 'author')
    orchestrator.run_until_blocked(w.id)
    session.expire_all()
    partial.approve(segment.id, segment.revision, 'author')
    assert w.status == 'PAUSED_ATTEMPTS'

    path = f'/workflows/{w.id}'
    page = client.get(path)
    assert page.status_code == 200
    assert f'action="{path}/maintenance/continue"' in page.text
    assert f'action="{path}/retry-chapter"' in page.text
    assert len(provider.requests) == 7


def stopped(session, project, session_factory, clock):
    plan=v2_plan_payload()
    second=deepcopy(plan['chapters'][0]); second['ordinal']=2
    plan['chapters'].append(second)
    w=WorkflowService(session,clock=clock).start(project.id,'fake','scripted',2,DEFAULT_BUDGETS,generation_version=2)
    p=FakeProvider([response(plan,1),response({'title':'已有正文','body':body_with_evidence(5200)},2),
        ResponseFailure(FailureReason.SCHEMA),ResponseFailure(FailureReason.SCHEMA)])
    o=make_orchestrator(session_factory,p,clock)
    o.advance(w.id); WorkflowService(session,clock=clock).approve_plan(w.id,'author')
    o.run_until_blocked(w.id)
    session.expire_all(); assert w.status=='PAUSED_ATTEMPTS'
    return w


def coverage(passed=True):
    return {'goal':{'passed':passed,'excerpt':'守卫终于让开了城门','issues':[]},
        'ending_hook':{'passed':passed,'excerpt':'暗处的铃声忽然响起','issues':[]}}


def test_continue_preserves_body_and_advances_to_batch_approval(client,session,ready_project,session_factory,clock):
    w=stopped(session,ready_project,session_factory,clock)
    before=session.scalar(select(ChapterDraftRepair).where(ChapterDraftRepair.workflow_id==w.id))
    old=(before.id,deepcopy(before.latest_payload),before.latest_attempt_id)
    p=FakeProvider([response(coverage(),3),response({'summary':'摘要','state_delta':{}},4),
        response({'title':'第二章','body':body_with_evidence(5200)},5),response(coverage(),6),
        response({'summary':'摘要2','state_delta':{}},7),response({'passed':True,'issues':[],'evidence_queries':[]},8)])
    client.app.state.orchestrator_factory=lambda:make_orchestrator(session_factory,p,clock)
    path=f'/workflows/{w.id}'
    assert '保留已有正文，继续生成' in client.get(path).text
    data={'csrf_token':csrf(client,path),'expected_revision':w.revision}
    assert client.post(path+'/continue-generation',data=data).status_code==422
    data['provider_consent']='yes'
    assert client.post(path+'/continue-generation',data=data,follow_redirects=False).status_code==303
    assert client.post(path+'/continue-generation',data=data).status_code==422
    session.expire_all()
    assert w.status=='AWAITING_CONTENT_APPROVAL'
    assert (before.id,before.latest_payload,before.latest_attempt_id)==old
    assert [r.metadata['agent_role'] for r in p.requests]==['chapter_coverage_reviewer','chapter_summarizer','chapter_writer','chapter_coverage_reviewer','chapter_summarizer','batch_reviewer']
    assert not session.scalar(select(Chapter.id).where(Chapter.official_chapter_number.is_not(None)))


@pytest.mark.parametrize('failure_position',[0,1])
def test_continue_stops_at_first_failed_request(session,ready_project,session_factory,clock,failure_position):
    from ainovel.services.chapter_retry import authorize_chapter_retry
    w=stopped(session,ready_project,session_factory,clock)
    authorize_chapter_retry(session,w.id,w.revision,'author',clock=clock,continue_generation=True)
    script=([response(coverage(),3)] if failure_position else [])+[ResponseFailure(FailureReason.TRUNCATED)]
    p=FakeProvider(script)
    result=make_orchestrator(session_factory,p,clock).run_until_blocked(w.id)
    assert result.status.startswith('PAUSED_')
    assert len(p.requests)==failure_position+1


def test_failed_coverage_is_not_promoted(session,ready_project,session_factory,clock):
    from ainovel.services.chapter_retry import authorize_chapter_retry
    w=stopped(session,ready_project,session_factory,clock)
    authorize_chapter_retry(session,w.id,w.revision,'author',clock=clock,continue_generation=True)
    p=FakeProvider([response(coverage(False),3)])
    assert make_orchestrator(session_factory,p,clock).run_until_blocked(w.id).status=='PAUSED_REVIEW'
    assert session.scalar(select(WorkflowArtifact.id).where(WorkflowArtifact.workflow_id==w.id,WorkflowArtifact.kind=='chapter_draft')) is None
