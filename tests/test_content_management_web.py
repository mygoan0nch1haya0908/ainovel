import re
from test_workflow_web import csrf
from test_orchestrator import ready_project, session_factory, clock, make_orchestrator
from test_partial_approval_service import two_ready
from ainovel.models import ModelAttempt


def test_management_preview_csrf_and_independent_opinions(client,session,approved_chapter):
    p=approved_chapter.project_id; path=f'/projects/{p}/content-management'
    assert client.get(path).status_code==200
    note_path=f'/projects/{p}/review-notes/save'
    assert client.post(note_path,data={'body':'保留主角动机'}).status_code==403
    token=csrf(client,path)
    assert client.post(note_path,data={'csrf_token':token,'body':'保留主角动机'}).status_code==200
    before=session.query(ModelAttempt).count()
    result=client.post(f'/projects/{p}/content-cleanup/preview',data={'csrf_token':token,'scope':'all'})
    assert result.status_code==200 and '保留 1 条有效审阅意见' in result.text
    session.expire_all(); assert approved_chapter.body
    from ainovel.services.review_notes import ReviewNotes
    note=ReviewNotes(session).list(p)[0]
    result=client.post(f'/projects/{p}/review-notes/delete-preview',data={'csrf_token':token,'selected':note.id})
    assert '只删除以下审阅意见' in result.text
    import json
    assert client.post(f'/projects/{p}/review-notes/delete',data={'csrf_token':token,
        'confirmation':'删除意见','expected':json.dumps({note.id:note.revision})}).status_code==200
    session.expire_all(); assert approved_chapter.body
    assert session.query(ModelAttempt).count()==before


def test_cleanup_old_links_do_not_resume_deleted_drafts(client,session,two_ready):
    from ainovel.services.content_cleanup import ContentCleanup
    from ainovel.models import NovelProject
    w=two_ready; p=session.get(NovelProject,w.project_id)
    cleanup=ContentCleanup(session); preview=cleanup.preview(p.id,'all')
    cleanup.execute(p.id,'all',preview['fingerprint'],p.title)
    for suffix in ('','/partial-review','/automatic-correction'):
        result=client.get(f'/workflows/{w.id}'+suffix,follow_redirects=False)
        assert result.status_code==303 and result.headers['location'].endswith('/content-management')
    assert client.post(f'/workflows/{w.id}/run').status_code==409


def test_writer_uses_scoped_opinions_without_extra_model_call(session,ready_project,clock,session_factory):
    from ainovel.services.review_notes import ReviewNotes
    from test_creation_first_flow import start,script
    from ainovel.providers.fake import FakeProvider
    from ainovel.services.workflows import WorkflowService
    notes=ReviewNotes(session)
    notes.add(ready_project.id,'全书不要提前揭示真相。')
    excluded=notes.add(ready_project.id,'第十章才能解释线索。',10,10)
    w=start(session,ready_project,clock)
    p=FakeProvider(script());o=make_orchestrator(session_factory,p,clock)
    o.advance(w.id);WorkflowService(session,clock=clock).approve_plan(w.id,'author')
    assert o.run_until_blocked(w.id).status=='AWAITING_CONTENT_APPROVAL'
    sent=p.requests[1].input_payload['author_review_notes']
    assert len(sent)==1 and '不要提前' in sent[0]['text']
    assert len(p.requests)==4
