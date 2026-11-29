from copy import deepcopy
from hashlib import sha256
import pytest
from sqlalchemy import select
from test_orchestrator import ready_project, session_factory, clock, response, make_orchestrator
from test_draft_repair import v2_plan_payload, body_with_evidence
from test_continue_generation import coverage
from ainovel.models import WorkflowArtifact, WorkflowStep, ModelAttempt, ProjectLLMClaim
from ainovel.providers.fake import FakeProvider
from ainovel.providers.diagnostics import ResponseFailure, FailureReason
from ainovel.services.workflows import WorkflowService, DEFAULT_BUDGETS


@pytest.fixture
def two_ready(session, ready_project, session_factory, clock):
    plan=v2_plan_payload()
    for number in range(2,6):
        chapter=deepcopy(plan['chapters'][0]); chapter['ordinal']=number
        plan['chapters'].append(chapter)
    w=WorkflowService(session,clock=clock).start(ready_project.id,'fake','scripted',5,DEFAULT_BUDGETS,generation_version=2,automatic_maintenance=False)
    p=FakeProvider([response(plan,1),response({'title':'一','body':body_with_evidence(5200)},2),response(coverage(),3),
        response({'summary':'第一章摘要','state_delta':{}},4),response({'title':'二','body':body_with_evidence(5200)},5),response(coverage(),6),
        ResponseFailure(FailureReason.SCHEMA),ResponseFailure(FailureReason.SCHEMA)])
    o=make_orchestrator(session_factory,p,clock);o.advance(w.id)
    WorkflowService(session,clock=clock).approve_plan(w.id,'author');o.run_until_blocked(w.id)
    session.expire_all();assert w.status=='PAUSED_ATTEMPTS'
    return w


def second_draft(session,w):
    return session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.workflow_id==w.id, WorkflowArtifact.kind=='chapter_draft',WorkflowArtifact.ordinal==2))


def test_summary_completion_preserves_attempts_and_unlocks_prefix(session,two_ready):
    from ainovel.services.partial_approval import PartialApprovalService
    service=PartialApprovalService(session);w=two_ready
    eligibility=service.eligibility(w.id)
    assert (eligibility.approved_through,eligibility.readable_through,eligibility.approvable_through)==(0,2,1)
    before=(w.model_calls_used,session.query(ModelAttempt).count())
    body=second_draft(session,w)
    service.confirm_summary(w.id,2,w.revision,body.content_hash,'第二章摘要',{},'author',confirm_no_changes=True)
    assert service.eligibility(w.id).approvable_through==2
    assert before==(w.model_calls_used,session.query(ModelAttempt).count())
    segment=service.prepare(w.id,2,w.revision,'author')
    assert (segment.start_ordinal,segment.end_ordinal)==(1,2)
    with pytest.raises(ValueError):service.prepare(w.id,2,w.revision,'author')
    with pytest.raises(ValueError, match='segment'):
        WorkflowService(session)._resumable_step(w)


@pytest.mark.parametrize('case',['blank','stale','unconfirmed_empty','running'])
def test_invalid_summary_has_no_side_effect(session,two_ready,case):
    from ainovel.services.partial_approval import PartialApprovalService
    w=two_ready;body=second_draft(session,w)
    if case=='running':
        session.add(ProjectLLMClaim(project_id=w.project_id,owner_id='test'));session.commit()
    before=session.query(WorkflowArtifact).count()
    with pytest.raises(ValueError):
        PartialApprovalService(session).confirm_summary(w.id,2,w.revision,'stale' if case=='stale' else body.content_hash,
            ' ' if case=='blank' else '摘要',{},'author',confirm_no_changes=case!='unconfirmed_empty')
    session.rollback()
    assert session.query(WorkflowArtifact).count()==before


def test_cancel_prepared_segment_restores_pause_without_losing_artifacts(session,two_ready):
    from ainovel.services.partial_approval import PartialApprovalService, active_segment
    w=two_ready;s=PartialApprovalService(session);before=session.query(WorkflowArtifact).count()
    position=w.current_position
    seg=s.prepare(w.id,1,w.revision,'author')
    s.cancel(seg.id,seg.revision,'author')
    assert active_segment(session,w.id) is None
    assert w.current_position==position and w.status=='PAUSED_AUTHOR_CONFIRMATION'
    assert session.query(WorkflowArtifact).count()==before
    assert WorkflowService(session).reconcile_batch_decision(w.id).status=='PAUSED_AUTHOR_CONFIRMATION'


def test_rejection_keeps_history_and_requires_explicit_revision(session,two_ready,session_factory,clock):
    from test_partial_approval_commit import ready_segment
    from ainovel.services.partial_approval import PartialApprovalService
    from ainovel.models import Chapter
    w=two_ready;s=PartialApprovalService(session)
    seg=ready_segment(session,w,session_factory,clock)
    before=session.query(WorkflowArtifact).count()
    s.reject(seg.id,seg.revision,'第二章节奏太快','author')
    assert seg.status=='REJECTED' and session.query(WorkflowArtifact).count()==before
    assert session.query(Chapter).filter(Chapter.official_chapter_number.is_not(None)).count()==0
    assert WorkflowService(session).reconcile_batch_decision(w.id).status=='PAUSED_AUTHOR_CONFIRMATION'
    s.revise(seg.id,seg.revision,w.revision,'author')
    assert w.current_position==1 and w.status=='PAUSED_AUTHOR_CONFIRMATION'
    assert s.eligibility(w.id).approvable_through==0
    assert session.query(WorkflowArtifact).count()==before
    # Revision must actually reach the writer, not just reset its UI state.
    provider=FakeProvider([response({'title':'修改后','body':body_with_evidence(5300)},9)])
    WorkflowService(session,clock=clock).resume(w.id)
    make_orchestrator(session_factory,provider,clock).advance(w.id)
    session.expire_all()
    writer=session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,
        WorkflowStep.kind=='WRITING',WorkflowStep.ordinal==1))
    assert writer.status=='COMPLETED'
