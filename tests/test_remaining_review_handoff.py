from sqlalchemy import select
import pytest
from test_orchestrator import ready_project, session_factory, clock, make_orchestrator
from test_partial_approval_service import two_ready
from test_partial_approval_commit import ready_segment
from test_creation_first_flow import script
from ainovel.models import Chapter, WorkflowApprovalSegment
from ainovel.providers.fake import FakeProvider
from ainovel.services.creation_first import install
from ainovel.services.partial_approval import PartialApprovalService, active_segment


@pytest.mark.parametrize('review_passed', [True, False])
def test_remaining_chapters_flow_directly_to_review_without_reapproving_prefix(
        session, two_ready, session_factory, clock, client, review_passed):
    w = two_ready
    service = PartialApprovalService(session)
    first = ready_segment(session, w, session_factory, clock)
    service.approve(first.id, first.revision, 'author')
    official = [(c.id, c.body) for c in session.scalars(select(Chapter).where(Chapter.status == 'official'))]
    install(session, w.id)
    session.commit()
    service.resume_remaining(w.id, w.revision, 'author')
    replies = script(3)[1:]
    if not review_passed:
        replies[-1].structured.update(passed=False, issues=['关键事件前后矛盾'], evidence_queries=[])
    p = FakeProvider(replies)
    o = make_orchestrator(session_factory, p, clock)
    assert o.run_until_blocked(w.id).status == ('AWAITING_CONTENT_APPROVAL' if review_passed else 'PAUSED_REVIEW')
    session.expire_all()
    segment = active_segment(session, w.id)
    assert (segment.start_ordinal, segment.end_ordinal) == (3, 5)
    assert len(p.requests) == 7
    assert [r['ordinal'] for r in p.requests[-1].input_payload['chapter_reports']] == [3, 4, 5]
    assert [(c.id, c.body) for c in session.scalars(select(Chapter).where(Chapter.status == 'official'))] == official
    count = session.query(WorkflowApprovalSegment).count()
    o.run_until_blocked(w.id)
    assert session.query(WorkflowApprovalSegment).count() == count and len(p.requests) == 7
    if not review_passed:
        assert segment.status == 'PREPARING'
        page = client.get(f'/workflows/{w.id}/partial-review')
        assert page.status_code == 200 and '提交意见并让 AI 修改' in page.text
        assert '驳回本段并记录重写要求' in page.text
        return
    assert segment.status == 'AWAITING_REVIEW'
    page = client.get(f'/workflows/{w.id}')
    assert '审阅并保存剩余章节' in page.text
    from test_workflow_web import csrf
    result = client.post(f'/workflows/{w.id}/run', data={
        'csrf_token': csrf(client, f'/workflows/{w.id}')}, follow_redirects=False)
    assert result.status_code == 303
    assert result.headers['location'] == f'/workflows/{w.id}/partial-review'
