import pytest
from ainovel.agents.author_edit import apply_edits, AuthorEditProposal
from test_orchestrator import ready_project, session_factory, clock, make_orchestrator, response
from test_partial_approval_service import two_ready
from ainovel.providers.fake import FakeProvider
from ainovel.services.author_edits import AuthorEditService
from ainovel.services.partial_approval import PartialApprovalService
from ainovel.models import WorkflowStep, WorkflowArtifact, ModelAttempt, ReviewNote
from sqlalchemy import select


def test_exact_edits_preserve_rest_and_reject_ambiguous_or_overlapping():
    body = '甲来到城门。乙在街角。' + '路人走过。' * 1000
    proposal = AuthorEditProposal(edits=[{'old': '甲来到城门。', 'new': '甲来到城门，停下脚步。'}])
    changed = apply_edits(body, proposal)
    assert changed == body.replace('甲来到城门。', '甲来到城门，停下脚步。', 1)
    for edits in ([{'old': '路人走过。', 'new': '人走过。'}],
                  [{'old': '甲来到城门。', 'new': '甲。'}, {'old': '来到城门', 'new': '进入城门'}],
                  [{'old': body, 'new': '新正文'}]):
        with pytest.raises(ValueError):
            apply_edits(body, AuthorEditProposal(edits=edits))


def test_proposal_never_accepts_empty_or_unchanged():
    with pytest.raises(ValueError):
        AuthorEditProposal(edits=[])
    with pytest.raises(ValueError):
        AuthorEditProposal(edits=[{'old':'原句', 'new':'原句'}])


@pytest.mark.parametrize('creation_first',[False,True])
def test_proposal_then_adopt_retains_body_and_invalidates_only_checks(session,two_ready,session_factory,clock,creation_first):
    w=two_ready;service=AuthorEditService(session);partial=PartialApprovalService(session)
    old=partial._artifact(w.id,'chapter_draft',1)
    before_body=old.payload['body']
    if creation_first:
        from test_creation_first_flow import install
        from ainovel.models import ChapterDraftRepair
        install(session,w.id)
        writer=session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,WorkflowStep.kind=='WRITING',WorkflowStep.ordinal==2))
        state=session.scalar(select(ChapterDraftRepair).where(ChapterDraftRepair.writing_step_id==writer.id))
        state.latest_payload={**state.latest_payload,'memory_candidates':[]}
        session.commit()
    segment=partial.prepare(w.id,1,w.revision,'author')
    request=service.prepare(w.id,w.revision,1,'把开头描写稍作调整，保留情节。')
    payload={'edits':[{'old':before_body[:40],'new':before_body[:40]+'他停下脚步。'}]}
    provider=FakeProvider([response(payload,95)])
    make_orchestrator(session_factory,provider,clock).run_until_blocked(w.id)
    session.expire_all()
    assert len(provider.requests)==1
    assert 'feedback' in provider.requests[0].input_payload
    assert partial._artifact(w.id,'chapter_draft',1).id==old.id
    assert session.scalar(select(ReviewNote).where(ReviewNote.source_key=='author-edit:'+request.id))
    assert w.status=='PAUSED_AUTHOR_CONFIRMATION'
    service.adopt(request.id,w.revision)
    session.expire_all()
    assert partial._artifact(w.id,'chapter_work_draft',1).payload['body']==before_body[:40]+'他停下脚步。'+before_body[40:]
    assert partial._artifact(w.id,'chapter_draft',1) is None  # Await fresh coverage.
    assert old.payload['body']==before_body
    assert segment.status=='CANCELLED'
    assert partial._artifact(w.id,'chapter_work_draft',2) is not None
    assert partial._artifact(w.id,'chapter_summary_delta',1) is None
    with pytest.raises(ValueError,match='复检'): service.prepare(w.id,w.revision,2,'另一章修改')
    with pytest.raises(ValueError): service.adopt(request.id,w.revision)
    from test_continue_generation import coverage
    service.start_recheck(request.id,w.revision)
    replies=[response(coverage(),100),response({'changes':[]} if creation_first else {'summary':'修改后第一章摘要','state_delta':{}},101),response(coverage(),102)]
    if not creation_first: replies.append(response({'summary':'第二章摘要','state_delta':{}},103))
    checks=FakeProvider(replies)
    make_orchestrator(session_factory,checks,clock).run_until_blocked(w.id)
    session.expire_all()
    expected=['chapter_coverage_reviewer','chapter_summarizer','chapter_coverage_reviewer']
    if not creation_first:expected.append('chapter_summarizer')
    assert [r.metadata['agent_role'] for r in checks.requests]==expected
    assert request.payload['status']=='RECHECKED'
    assert partial.eligibility(w.id).approvable_through==2
    assert w.status=='PAUSED_AUTHOR_CONFIRMATION'
    assert partial._artifact(w.id,'chapter_draft',1).payload['body']==before_body[:40]+'他停下脚步。'+before_body[40:]


def test_discard_and_stale_version_never_change_body(session,two_ready):
    w=two_ready;s=AuthorEditService(session)
    before=session.query(ModelAttempt).count()
    request=s.prepare(w.id,w.revision,1,'仅修改一句话')
    with pytest.raises(ValueError): s.prepare(w.id,w.revision,1,'双击不重复')
    with pytest.raises(ValueError): s.discard(request.id,w.revision-1)
    s.discard(request.id,w.revision)
    assert request.payload['status']=='DISCARDED'
    assert session.query(ModelAttempt).count()==before
