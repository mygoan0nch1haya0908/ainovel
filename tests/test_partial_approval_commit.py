import pytest
from sqlalchemy import select
from test_partial_approval_service import two_ready, second_draft
from test_orchestrator import ready_project, session_factory, clock, response, make_orchestrator
from ainovel.models import Chapter, GenerationWorkflow, WorkflowApprovalSegment, NovelProject
from ainovel.providers.fake import FakeProvider


def ready_segment(session,w,session_factory,clock):
    from ainovel.services.partial_approval import PartialApprovalService
    s=PartialApprovalService(session)
    if s.eligibility(w.id).approvable_through<2:
        s.confirm_summary(w.id,2,w.revision,second_draft(session,w).content_hash,'第二章摘要',{},'author',confirm_no_changes=True)
    segment=s.prepare(w.id,2,w.revision,'author')
    s.start_review(segment.id,segment.revision,'author')
    p=FakeProvider([response({'passed':True,'issues':[],'evidence_queries':[]},9)])
    result=make_orchestrator(session_factory,p,clock).run_until_blocked(w.id)
    assert result.status=='AWAITING_CONTENT_APPROVAL'
    session.expire_all()
    assert [r['ordinal'] for r in p.requests[0].input_payload['chapter_reports']]==[1,2]
    return segment


def test_approval_saves_prefix_once_and_preserves_remaining(session,two_ready,session_factory,clock):
    from ainovel.services.partial_approval import PartialApprovalService
    w=two_ready;seg=ready_segment(session,w,session_factory,clock)
    before=w.model_calls_used
    service=PartialApprovalService(session)
    batch=service.approve(seg.id,seg.revision,'author')
    session.expire_all()
    assert batch.status=='approved'
    assert w.status=='PAUSED_AUTHOR_CONFIRMATION'
    chapters=list(session.scalars(select(Chapter).where(Chapter.project_id==w.project_id).order_by(Chapter.official_chapter_number)))
    assert [c.official_chapter_number for c in chapters]==[1,2]
    with pytest.raises(ValueError):service.approve(seg.id,seg.revision,'author')
    assert session.query(Chapter).count()==2
    assert w.model_calls_used==before
    assert session.get(NovelProject,w.project_id).active_workflow_id==w.id
    from ainovel.services.workflows import WorkflowService
    reconciled = WorkflowService(session).reconcile_batch_decision(w.id)
    assert reconciled.status == 'PAUSED_AUTHOR_CONFIRMATION'


def test_memory_failure_rolls_back_all_promotions(session,two_ready,session_factory,clock,monkeypatch):
    from ainovel.services.partial_approval import PartialApprovalService
    from ainovel.services.story_memory import StoryMemoryService
    seg=ready_segment(session,two_ready,session_factory,clock)
    def fail(*args):raise ValueError('injected memory failure')
    monkeypatch.setattr(StoryMemoryService,'promote_batch',fail)
    with pytest.raises(ValueError,match='injected'):
        PartialApprovalService(session).approve(seg.id,seg.revision,'author')
    session.expire_all()
    assert session.get(NovelProject,two_ready.project_id).next_official_chapter_number==1
    assert not session.scalar(select(Chapter.id).where(Chapter.official_chapter_number.is_not(None)))
    assert seg.status=='AWAITING_REVIEW'


def test_competing_approvals_have_one_winner(session,two_ready,session_factory,clock):
    from concurrent.futures import ThreadPoolExecutor
    from ainovel.services.partial_approval import PartialApprovalService
    seg=ready_segment(session,two_ready,session_factory,clock)
    ident,revision=seg.id,seg.revision
    session.rollback()
    def approve():
        with session_factory() as db:
            try:
                PartialApprovalService(db).approve(ident,revision,'author')
                return 'saved'
            except ValueError:
                db.rollback();return 'conflict'
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(lambda _:approve(),range(2)))
    assert sorted(results)==['conflict','saved']
    session.expire_all()
    assert session.query(Chapter).filter(Chapter.official_chapter_number.is_not(None)).count()==2


def test_changed_candidate_body_cannot_reuse_range_review(session,two_ready,session_factory,clock):
    from ainovel.services.partial_approval import PartialApprovalService
    from ainovel.services.batches import BatchService
    seg=ready_segment(session,two_ready,session_factory,clock)
    c=session.scalar(select(Chapter).where(Chapter.batch_id==seg.batch_id))
    BatchService(session).replace_candidate_body(c.id,'改'*5000)
    with pytest.raises(ValueError):PartialApprovalService(session).approve(seg.id,seg.revision,'author')
    session.rollback()
    assert c.official_chapter_number is None


def test_cancelling_remaining_work_keeps_official_prefix(session,two_ready,session_factory,clock):
    from ainovel.services.partial_approval import PartialApprovalService
    from ainovel.services.workflows import WorkflowService
    seg=ready_segment(session,two_ready,session_factory,clock)
    PartialApprovalService(session).approve(seg.id,seg.revision,'author')
    assert WorkflowService(session).can_cancel(two_ready.id)
    WorkflowService(session).cancel(two_ready.id,'author')
    assert session.query(Chapter).filter(Chapter.status=='official').count()==2
