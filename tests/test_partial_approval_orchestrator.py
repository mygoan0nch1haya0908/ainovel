from hashlib import sha256
from sqlalchemy import select
from test_orchestrator import ready_project, session_factory, clock, response, make_orchestrator
from test_partial_approval_service import two_ready, second_draft
from test_partial_approval_commit import ready_segment
from test_draft_repair import body_with_evidence
from test_continue_generation import coverage
from ainovel.models import Chapter, WorkflowStep, WorkflowApprovalSegment
from ainovel.providers.fake import FakeProvider
from ainovel.services.partial_approval import PartialApprovalService


def test_targeted_official_summary_requires_original_approval_proof(session, two_ready, session_factory, clock):
    from ainovel.services.context import ContextIndexService

    workflow = two_ready
    partial = PartialApprovalService(session)
    segment = ready_segment(session, workflow, session_factory, clock)
    partial.approve(segment.id, segment.revision, 'author')
    index = ContextIndexService(session)
    records = index._official_memory_records(workflow.project_id, chapter_numbers=(1,))
    assert any(row['source_type'] == 'chapter_summary' for row in records)

    summary = partial._artifact(workflow.id, 'chapter_summary_delta', 1)
    summary.text_content = '审批后未经采用的摘要'
    summary.payload = {**summary.payload, 'summary': summary.text_content}
    summary.content_hash = sha256(summary.text_content.encode()).hexdigest()
    session.flush()
    assert index._official_memory_records(workflow.project_id, chapter_numbers=(1,)) == []
    assert index._official_memory_records(workflow.project_id, chapter_numbers=(2,))


def test_two_then_three_keeps_plan_and_never_rewrites_prefix(session,two_ready,session_factory,clock):
    w=two_ready;s=PartialApprovalService(session)
    plan_hash=s._plan(w.id).content_hash
    first=ready_segment(session,w,session_factory,clock)
    s.approve(first.id,first.revision,'author')
    saved=list(session.scalars(select(Chapter).where(Chapter.status=='official').order_by(Chapter.official_chapter_number)))
    hashes=[sha256(c.body.encode()).hexdigest() for c in saved]
    s.resume_remaining(w.id,w.revision,'author')
    replies=[]
    for n in (3,4,5):
        replies.extend([response({'title':str(n),'body':body_with_evidence(5200)},n*3),
                        response(coverage(),n*3+1),response({'summary':f'摘要{n}','state_delta':{}},n*3+2)])
    p=FakeProvider(replies)
    result=make_orchestrator(session_factory,p,clock).run_until_blocked(w.id)
    assert result.status=='PAUSED_AUTHOR_CONFIRMATION'
    assert len(p.requests)==9
    assert [r.metadata['ordinal'] for r in p.requests if r.metadata['agent_role']=='chapter_writer']==['3','4','5']
    third=p.requests[0].input_payload
    assert third['previous_candidate_summaries']==[]
    assert [c['ordinal'] for c in third['previous_official_summaries']]==[1,2]
    import json
    assert json.dumps(third,ensure_ascii=False).count('第一章摘要')==1
    session.expire_all()
    last=s.prepare(w.id,5,w.revision,'author')
    s.start_review(last.id,last.revision,'author')
    review=FakeProvider([response({'passed':True,'issues':[],'evidence_queries':[]},30)])
    assert make_orchestrator(session_factory,review,clock).run_until_blocked(w.id).status=='AWAITING_CONTENT_APPROVAL'
    assert [r['ordinal'] for r in review.requests[0].input_payload['chapter_reports']]==[3,4,5]
    session.expire_all();s.approve(last.id,last.revision,'author');session.expire_all()
    chapters=list(session.scalars(select(Chapter).where(Chapter.status=='official').order_by(Chapter.official_chapter_number)))
    assert [c.official_chapter_number for c in chapters]==[1,2,3,4,5]
    assert [sha256(c.body.encode()).hexdigest() for c in chapters[:2]]==hashes
    assert w.status=='COMPLETED' and s._plan(w.id).content_hash==plan_hash
    from ainovel.services.context import ContextIndexService
    records=ContextIndexService(session)._official_memory_records(w.project_id)
    assert {r['canonical_source_id'] for r in records if r['source_type']=='chapter_summary'}=={c.id for c in chapters}
    for number in (3,4,5):
        summary=next(r for r in records if r['source_type']=='chapter_summary' and r['canonical_source_id']==chapters[number-1].id)
        assert f'摘要{number}' in summary['text']
