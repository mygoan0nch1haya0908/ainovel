from test_orchestrator import ready_project, session_factory, clock, make_orchestrator, response
from test_partial_approval_service import two_ready
from test_workflow_web import csrf
from ainovel.providers.fake import FakeProvider
from ainovel.models import ModelAttempt
from ainovel.services.author_edits import open_edit
from ainovel.services.partial_approval import PartialApprovalService


def test_single_form_save_or_propose_and_double_submit(client,session,two_ready,session_factory,clock):
    w=two_ready;path=f'/workflows/{w.id}/partial-review'
    page=client.get(path)
    assert '提交意见并让 AI 修改' in page.text and '仅保存意见' in page.text
    endpoint=f'/workflows/{w.id}/author-edit'
    data={'expected_revision':w.revision,'ordinal':1,'feedback':'开头加一个停顿。','action':'propose'}
    assert client.post(endpoint,data=data).status_code==403
    data['csrf_token']=csrf(client,path)
    assert client.post(endpoint,data=data).status_code==422
    body=PartialApprovalService(session)._artifact(w.id,'chapter_draft',1).payload['body']
    provider=FakeProvider([response({'edits':[{'old':body[:40],'new':body[:40]+'他停下脚步。'}]},96)])
    client.app.state.orchestrator_factory=lambda:make_orchestrator(session_factory,provider,clock)
    data['provider_consent']='yes'
    result=client.post(endpoint,data=data)
    assert result.status_code==200 and '采用修改并继续审阅' in result.text
    assert '修改前' in result.text and '修改后' in result.text
    assert len(provider.requests)==1
    assert client.post(endpoint,data=data).status_code==422
    assert len(provider.requests)==1
    session.expire_all();edit=open_edit(session,w.id)
    assert edit is not None
    workflow_page=client.get(f'/workflows/{w.id}')
    assert workflow_page.status_code==200 and '处理局部修改，继续审阅' in workflow_page.text
    assert '当前状态没有可用的作者操作' not in workflow_page.text


def test_save_only_does_not_reject_or_call_model(client,session,two_ready):
    w=two_ready;path=f'/workflows/{w.id}/partial-review';before=session.query(ModelAttempt).count()
    result=client.post(f'/workflows/{w.id}/author-edit',data={'csrf_token':csrf(client,path),
        'expected_revision':w.revision,'ordinal':1,'feedback':'保留人物动机','action':'save'})
    assert result.status_code==200 and '意见已保存' in result.text
    assert session.query(ModelAttempt).count()==before
    assert open_edit(session,w.id) is None


def test_edit_available_for_written_body_after_coverage_failure(client,session,ready_project,session_factory,clock):
    from test_continue_generation import stopped
    w=stopped(session,ready_project,session_factory,clock)
    page=client.get(f'/workflows/{w.id}/partial-review')
    assert '提交意见并让 AI 修改' in page.text
    from ainovel.services.author_edits import AuthorEditService
    edit=AuthorEditService(session).prepare(w.id,w.revision,1,'修改门口的反应')
    assert edit.payload['body_id']


def test_invalid_diff_is_not_adoptable_and_can_return(client,session,two_ready,session_factory,clock):
    w=two_ready;path=f'/workflows/{w.id}/partial-review'
    provider=FakeProvider([response({'edits':[{'old':'原文并不存在的片段','new':'不能应用'}]},99)])
    client.app.state.orchestrator_factory=lambda:make_orchestrator(session_factory,provider,clock)
    result=client.post(f'/workflows/{w.id}/author-edit',data={'csrf_token':csrf(client,path),
        'expected_revision':w.revision,'ordinal':1,'feedback':'修改一句话','action':'propose','provider_consent':'yes'})
    assert '尚未得到可用修改' in result.text
    assert '采用修改并继续审阅' not in result.text
    assert len(provider.requests)==1
    session.expire_all();edit=open_edit(session,w.id)
    assert client.post(f'/workflows/{w.id}/author-edit/{edit.id}/discard',data={
        'csrf_token':csrf(client,path),'expected_revision':w.revision}).status_code==200
    session.expire_all();assert open_edit(session,w.id) is None

def test_range_note_and_proposal(client,session,two_ready,session_factory,clock):
    from sqlalchemy import select
    from ainovel.models import ReviewNote
    w=two_ready
    path=f'/workflows/{w.id}/author-edit'
    data=dict(csrf_token=csrf(client,path),expected_revision=w.revision,ordinal=1,end_ordinal=2,
              feedback='两章分别补充停顿',action='save')
    saved=client.post(path,data=data)
    assert saved.status_code==200 and '意见已保存' in saved.text
    note=session.scalar(select(ReviewNote).where(ReviewNote.body==data['feedback']))
    assert (note.start_chapter,note.end_chapter)==(1,2)
    assert 'value="2" selected' in client.get(path+'?note_id='+note.id).text
    assert client.post(path,data={**data,'ordinal':2,'end_ordinal':1}).status_code==422
    assert client.post(path,data={**data,'end_ordinal':3}).status_code==422
    assert client.post(path,data={**data,'end_ordinal':'','feedback':'单章'}).status_code==200
    partial=PartialApprovalService(session)
    original={n:partial._artifact(w.id,'chapter_draft',n).payload['body'] for n in (1,2)}
    edits=[dict(ordinal=n,old=b[:40],new=b[:40]+f'他停了{n}秒。') for n,b in original.items()]
    provider=FakeProvider([response({'edits':edits},97)])
    client.app.state.orchestrator_factory=lambda:make_orchestrator(session_factory,provider,clock)
    page=client.post(path,data={**data,'action':'propose','provider_consent':'yes'})
    assert '采用修改并继续审阅' in page.text and '本批第 2 章 · 修改' in page.text
    assert len(provider.requests)==1 and [c['ordinal'] for c in provider.requests[0].input_payload['chapters']]==[1,2]
    session.expire_all()
    edit=open_edit(session,w.id)
    for n,b in original.items(): assert partial._artifact(w.id,'chapter_draft',n).payload['body']==b
    assert client.post(path+f'/{edit.id}/adopt',data=dict(csrf_token=data['csrf_token'],expected_revision=w.revision)).status_code==200
    session.expire_all()
    for n,b in original.items(): assert partial._artifact(w.id,'chapter_work_draft',n).payload['body']==b[:40]+f'他停了{n}秒。'+b[40:]
    assert edit.payload['status']=='APPLIED'


def test_range_rejects_invalid_second_chapter_without_applying_first(client,session,two_ready,session_factory,clock):
    w=two_ready; path=f'/workflows/{w.id}/author-edit'
    partial=PartialApprovalService(session)
    bodies=[partial._artifact(w.id,'chapter_draft',n) for n in (1,2)]
    old=bodies[0].payload['body'][:40]
    provider=FakeProvider([response({'edits':[dict(ordinal=1,old=old,new=old+'停顿。'),
                                               dict(ordinal=2,old='并不存在的引用',new='改文')]},98)])
    client.app.state.orchestrator_factory=lambda:make_orchestrator(session_factory,provider,clock)
    page=client.post(path,data=dict(csrf_token=csrf(client,path),expected_revision=w.revision,ordinal=1,
        end_ordinal=2,feedback='两章一起修改',action='propose',provider_consent='yes'))
    assert '尚未得到可用修改' in page.text and '采用修改并继续审阅' not in page.text
    session.expire_all()
    assert [partial._artifact(w.id,'chapter_draft',n).id for n in (1,2)]==[b.id for b in bodies]
