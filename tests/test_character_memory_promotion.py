import pytest
from sqlalchemy import select
from test_orchestrator import ready_project,session_factory,clock
from test_partial_approval_service import two_ready
from test_partial_approval_commit import ready_segment
from test_character_candidates import summary_with_people
from ainovel.models import CharacterEntity,CharacterObservationRecord,StoryMemoryEntry


@pytest.mark.parametrize('resolved',[False,True])
def test_people_become_official_only_with_identity_and_chapter_approval(session,two_ready,session_factory,clock,resolved):
    from ainovel.services.character_memory import CharacterMemoryService
    from ainovel.services.partial_approval import PartialApprovalService
    summary,body=summary_with_people(session,two_ready)
    service=CharacterMemoryService(session);row=service.register(summary.id)[0];session.commit()
    if resolved:service.resolve(row.id,row.revision,'CREATE',None,'author')
    assert session.query(StoryMemoryEntry).count()==0
    segment=ready_segment(session,two_ready,session_factory,clock)
    batch=PartialApprovalService(session).approve(segment.id,segment.revision,'author')
    session.expire_all()
    assert row.chapter_id is not None
    assert row.status=='PENDING'  # Legacy workflow has no proven plot-point scope.
    service.promote_batch(batch.id,'author');session.commit()
    people=session.scalars(select(StoryMemoryEntry).where(StoryMemoryEntry.kind=='character')).all()
    assert len(people)==0
    if not resolved:
        service.resolve(row.id,row.revision,'CREATE',None,'author')
        assert row.status=='PENDING'


def test_scoped_people_have_point_scope_before_promotion(session,ready_project,session_factory,clock):
    from test_scoped_context_selection import scoped_fixture
    from test_partial_approval_scoped import StopAtThird
    from test_orchestrator import make_orchestrator
    from ainovel.services.workflows import WorkflowService
    from ainovel.services.character_memory import CharacterMemoryService
    from ainovel.services.partial_approval import PartialApprovalService
    w,step,card,roadmap=scoped_fixture(session,ready_project,5)
    o=make_orchestrator(session_factory,StopAtThird(),clock)
    o.advance(w.id);WorkflowService(session,clock=clock).approve_plan(w.id,'author');o.run_until_blocked(w.id)
    session.expire_all()
    summary,body=summary_with_people(session,w)
    s=CharacterMemoryService(session);row=s.register(summary.id)[0];session.commit()
    assert row.point_ids==[f'{roadmap.id}:p1']
    s.resolve(row.id,row.revision,'CREATE',None,'author')
    seg=ready_segment(session,w,session_factory,clock)
    PartialApprovalService(session).approve(seg.id,seg.revision,'author')
    session.expire_all()
    assert row.status=='OFFICIAL'
    entry=session.scalar(select(StoryMemoryEntry).where(StoryMemoryEntry.kind=='character'))
    assert entry.point_ids==row.point_ids


def test_identity_decision_is_revision_checked(session,two_ready):
    from ainovel.services.character_memory import CharacterMemoryService
    summary,_=summary_with_people(session,two_ready);s=CharacterMemoryService(session)
    row=s.register(summary.id)[0];session.commit();revision=row.revision
    s.resolve(row.id,revision,'REJECT',None,'author')
    with pytest.raises(ValueError):s.resolve(row.id,revision,'CREATE',None,'author')
    assert session.query(CharacterEntity).count()==0
