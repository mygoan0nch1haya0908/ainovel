from sqlalchemy import select
from test_orchestrator import ready_project, session_factory, clock, make_orchestrator, response
from test_scoped_context_selection import scoped_fixture
from test_scoped_memory_acceptance import CountingDemo
from ainovel.models import StoryStage, StoryMemoryEntry, WorkflowStep
from ainovel.services.partial_approval import PartialApprovalService
from ainovel.services.workflows import WorkflowService
from ainovel.services.scoped_context import ScopedContextService
from ainovel.services.context_policy import ContextPolicyService
from ainovel.services.story_memory import StoryMemoryService
from ainovel.providers.diagnostics import ResponseFailure, FailureReason


class StopAtThird(CountingDemo):
    stop=True
    def generate(self,request):
        if self.stop and request.metadata['agent_role']=='chapter_writer' and request.metadata['ordinal']=='3':
            raise ResponseFailure(FailureReason.SCHEMA)
        if request.metadata['agent_role']=='chapter_summarizer':
            return response({'summary':'经过确认的连续剧情摘要','state_delta':{}},50)
        return super().generate(request)


def test_scoped_partial_review_receives_requested_evidence(session,ready_project,session_factory,clock):
    from ainovel.providers.fake import FakeProvider
    from ainovel.services.writing_maintenance import enable_maintenance
    w,step,card,version=scoped_fixture(session,ready_project,5)
    preview=ScopedContextService(session).preview(w.id,step.id,card_id=card.id)
    ContextPolicyService(session).activate(w.id,card.id,preview.preview_fingerprint,'author');session.commit()
    o=make_orchestrator(session_factory,StopAtThird(),clock)
    o.advance(w.id);WorkflowService(session,clock=clock).approve_plan(w.id,'author');o.run_until_blocked(w.id)
    session.expire_all();s=PartialApprovalService(session)
    enable_maintenance(session, w.id, w.revision, 'author')
    seg=s.prepare(w.id,2,w.revision,'author');s.start_review(seg.id,seg.revision,'author')
    provider=FakeProvider([
        response({'passed':False,'issues':['need evidence'],'evidence_queries':['全书总纲']},90),
        response({'passed':True,'issues':[],'evidence_queries':[]},91)])
    result = make_orchestrator(session_factory,provider,clock).run_until_blocked(w.id)
    assert result.status == 'AWAITING_CONTENT_APPROVAL'
    assert len(provider.requests)==2
    for request in provider.requests:
        assert 'character_consistency' in request.input_payload
        assert '须执行 character_consistency.required_checks' in request.system_prompt
    evidence=provider.requests[1].input_payload['evidence']
    assert evidence and evidence[0]['query']=='全书总纲' and evidence[0]['text']


def test_partial_stage_progress_and_scoped_sources_remain_valid(session,ready_project,session_factory,clock):
    w,step,card,version=scoped_fixture(session,ready_project,5)
    preview=ScopedContextService(session).preview(w.id,step.id,card_id=card.id)
    ContextPolicyService(session).activate(w.id,card.id,preview.preview_fingerprint,'author');session.commit()
    source=StoryMemoryService(session).fingerprint(w.project_id)
    provider=StopAtThird();o=make_orchestrator(session_factory,provider,clock)
    o.advance(w.id);WorkflowService(session,clock=clock).approve_plan(w.id,'author');o.run_until_blocked(w.id)
    session.expire_all();s=PartialApprovalService(session)
    assert s.eligibility(w.id).approvable_through==2
    seg=s.prepare(w.id,2,w.revision,'author');s.start_review(seg.id,seg.revision,'author')
    assert o.run_until_blocked(w.id).status=='AWAITING_CONTENT_APPROVAL'
    session.expire_all();s.approve(seg.id,seg.revision,'author');session.expire_all()
    assert session.get(StoryStage,version.stage_id).confirmed_chapters==2
    assert WorkflowService(session)._inputs_are_current(w,ready_project)
    assert StoryMemoryService(session).fingerprint(w.project_id)==source
    entries=list(session.scalars(select(StoryMemoryEntry).where(StoryMemoryEntry.state_scope=='official')))
    assert len(entries)==2
    writer=session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,WorkflowStep.kind=='WRITING',WorkflowStep.ordinal==3))
    selected=ScopedContextService(session).select(w.id,writer.id)
    assert selected.missing==[]
    assert not [item for item in selected.required if item['kind']=='candidate_summary']
    # The writer was exhausted before partial approval. Existing explicit retry
    # remains required; use a new author grant rather than clearing counters.
    from ainovel.services.chapter_retry import authorize_chapter_retry
    assert w.status=='PAUSED_ATTEMPTS'
    authorize_chapter_retry(session,w.id,w.revision,'author',clock=clock,continue_generation=True)
    provider.stop=False
    assert o.run_until_blocked(w.id).status=='PAUSED_AUTHOR_CONFIRMATION'
    session.expire_all()
    seg=s.prepare(w.id,5,w.revision,'author');s.start_review(seg.id,seg.revision,'author')
    assert o.run_until_blocked(w.id).status=='AWAITING_CONTENT_APPROVAL'
    session.expire_all();s.approve(seg.id,seg.revision,'author');session.expire_all()
    assert session.get(StoryStage,version.stage_id).confirmed_chapters==5
