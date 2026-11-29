from test_orchestrator import ready_project, session_factory, clock
from test_partial_approval_service import two_ready, second_draft
from test_workflow_web import csrf
from ainovel.models import ModelAttempt
import pytest


def test_page_reads_finished_chapters_without_model_calls(client,session,two_ready):
    before=session.query(ModelAttempt).count()
    page=client.get(f'/workflows/{two_ready.id}/partial-review')
    assert page.status_code==200
    assert '先审阅已完成章节' in page.text and '章节记忆尚未完成' in page.text
    assert session.query(ModelAttempt).count()==before
    assert f'/workflows/{two_ready.id}/partial-review' in client.get(f'/workflows/{two_ready.id}').text


def test_summary_preview_then_confirmation_and_csrf(client,session,two_ready):
    w=two_ready;path=f'/workflows/{w.id}/partial-review'
    data={'expected_revision':w.revision,'body_hash':second_draft(session,w).content_hash,
          'summary':'作者核实的第二章摘要','state_delta':'{}','confirm_no_changes':'yes'}
    endpoint=path+'/summaries/2'
    assert client.post(endpoint,data=data).status_code==403
    data['csrf_token']=csrf(client,path)
    preview=client.post(endpoint,data=data)
    assert preview.status_code==200 and '确认保存摘要' in preview.text
    assert '作者核实的第二章摘要' in preview.text
    data['confirm']='yes'
    assert client.post(endpoint,data=data,follow_redirects=False).status_code==303
    assert client.post(endpoint,data=data,follow_redirects=False).status_code==422


def test_prepare_never_calls_provider_and_review_requires_consent(client,session,two_ready):
    from ainovel.services.partial_approval import active_segment
    w=two_ready;path=f'/workflows/{w.id}/partial-review';before=session.query(ModelAttempt).count()
    token=csrf(client,path)
    data={'csrf_token':token,'expected_revision':w.revision,'end_ordinal':2}
    assert client.post(path+'/prepare',data=data,follow_redirects=False).status_code==422
    data['end_ordinal']=1
    assert client.post(path+'/prepare',data=data,follow_redirects=False).status_code==303
    session.expire_all();seg=active_segment(session,w.id)
    assert client.post(f'/approval-segments/{seg.id}/review',data={'csrf_token':token,'expected_revision':seg.revision}).status_code==422
    assert session.query(ModelAttempt).count()==before


def test_summary_retry_calls_only_summary_and_returns_to_author(client,session,two_ready,session_factory,clock):
    from test_orchestrator import make_orchestrator,response
    from ainovel.providers.fake import FakeProvider
    provider=FakeProvider([response({'summary':'修复后的摘要','state_delta':{}},91)])
    client.app.state.orchestrator_factory=lambda:make_orchestrator(session_factory,provider,clock)
    w=two_ready;path=f'/workflows/{w.id}/partial-review';token=csrf(client,path)
    data={'csrf_token':token,'expected_revision':w.revision}
    endpoint=path+'/summaries/2/retry'
    assert client.post(endpoint,data=data).status_code==422
    data['provider_consent']='yes'
    assert client.post(endpoint,data=data,follow_redirects=False).status_code==303
    session.expire_all()
    assert w.status=='PAUSED_AUTHOR_CONFIRMATION'
    assert len(provider.requests)==1 and provider.requests[0].metadata['agent_role']=='chapter_summarizer'
    assert client.post(endpoint,data=data,follow_redirects=False).status_code==422


def test_failed_range_review_offers_author_feedback(client,session,two_ready,session_factory,clock):
    from ainovel.services.partial_approval import PartialApprovalService
    from test_orchestrator import make_orchestrator,response
    from ainovel.providers.fake import FakeProvider
    w=two_ready;service=PartialApprovalService(session)
    seg=service.prepare(w.id,1,w.revision,'author')
    service.start_review(seg.id,seg.revision,'author')
    provider=FakeProvider([response({'passed':False,'issues':['节奏需要修改'],'evidence_queries':[]},91)])
    make_orchestrator(session_factory,provider,clock).run_until_blocked(w.id)
    session.expire_all()
    assert w.status=='PAUSED_REVIEW'
    page=client.get(f'/workflows/{w.id}/partial-review')
    assert f'/approval-segments/{seg.id}/reject' in page.text


def test_partial_batch_revision_link_uses_partial_review(client,session,two_ready,session_factory,clock):
    from test_partial_approval_commit import ready_segment
    seg=ready_segment(session,two_ready,session_factory,clock)
    page=client.get(f'/batches/{seg.batch_id}')
    assert f'/workflows/{two_ready.id}/partial-review' in page.text
    assert f'/batches/{seg.batch_id}/revisions/new' not in page.text


@pytest.mark.parametrize('status', ['PAUSED_PROVIDER', 'PAUSED_ATTEMPTS', 'PAUSED_AUTHOR_CONFIRMATION', 'PAUSED_CONTEXT_OVERFLOW'])
def test_paused_review_keeps_feedback_entry_and_saves_without_model(client, session, two_ready, status):
    from ainovel.services.partial_approval import PartialApprovalService
    w = two_ready
    seg = PartialApprovalService(session).prepare(w.id, 1, w.revision, 'author')
    w.status = status
    session.commit()
    before = session.query(ModelAttempt).count()
    path = f'/workflows/{w.id}/partial-review'
    page = client.get(path)
    assert f'/approval-segments/{seg.id}/reject' in page.text
    assert '提出审阅意见' in page.text
    note = '保留侦探动机，修改角色首次出场的引入。'
    result = client.post(f'/approval-segments/{seg.id}/reject', data={
        'csrf_token': csrf(client, path), 'expected_revision': seg.revision, 'reason': note},
        follow_redirects=False)
    assert result.status_code == 303
    session.expire_all()
    assert seg.artifact_manifest['author_feedback'] == note and seg.status == 'REJECTED'
    assert session.query(ModelAttempt).count() == before
