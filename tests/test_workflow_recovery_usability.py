import pytest
from sqlalchemy import select
from test_orchestrator import ready_project, session_factory, clock
from test_partial_approval_service import two_ready
from test_memory_quote_repair import saved_failed_excerpt
from test_workflow_web import csrf
from ainovel.models import CharacterEntity, ModelAttempt, StoryMemoryEntry, AuditEvent


def test_progress_is_chapter_not_internal_position(client, two_ready):
    page = client.get(f'/workflows/{two_ready.id}')
    assert '本批第 2 / 5 章' in page.text
    assert '当前位置：6' not in page.text
    assert '手动处理人物姓名' in page.text


def test_recovery_editor_saves_without_calls(client, session, two_ready, session_factory, clock):
    w=two_ready; service, attempt, data=saved_failed_excerpt(session,w,session_factory,clock)
    path=f'/workflows/{w.id}/memory-recovery/2'
    page=client.get(path)
    assert page.status_code==200 and '保存修复并返回创作' in page.text
    assert path in client.get(f'/workflows/{w.id}/automatic-correction').text
    before=session.query(ModelAttempt).count()
    fields={'expected_revision':w.revision,'attempt_id':attempt.id,'body_hash':data['body_hash'],'confirm':'yes'}
    for k,v in data['patch']['changes'][0].items():
        fields[f'{k}_0']=str(v).lower() if isinstance(v,bool) else (v or '')
    assert client.post(path,data=fields).status_code==403
    fields['csrf_token']=csrf(client,path)
    assert client.post(path,data=fields,follow_redirects=False).status_code==303
    session.expire_all()
    assert w.last_error_code is None and w.current_position==7
    assert session.query(ModelAttempt).count()==before and not session.query(StoryMemoryEntry).count()
    assert f'action="/workflows/{w.id}/resume"' in client.get(f'/workflows/{w.id}').text
    assert client.post(path,data=fields).status_code in (409,422)


def test_name_confirmation_is_explicit_and_evidence_bound(session,two_ready,session_factory,clock):
    from ainovel.services.partial_approval import PartialApprovalService
    w=two_ready; m,attempt,data=saved_failed_excerpt(session,w,session_factory,clock)
    from ainovel.services.writing_maintenance import enable_maintenance
    enable_maintenance(session,w.id,w.revision,'author')
    patch={'_memory_version':1,'changes':[{**data['patch']['changes'][0], 'module':'CHARACTERS','subject':'林舟·维恩','quote':'林舟昨夜登门。'}]}
    s=PartialApprovalService(session)
    with pytest.raises(ValueError):
        s.confirm_summary(w.id,2,w.revision,data['body_hash'],'',patch,'author')
    with pytest.raises(ValueError):
        s.confirm_summary(w.id,2,w.revision,data['body_hash'],'',patch,'system',_author_names={0:'林舟'})
    with pytest.raises(ValueError):
        s.confirm_summary(w.id,2,w.revision,data['body_hash'],'',patch,'author',_author_names={0:'不存在的人名'})
    result=s.confirm_summary(w.id,2,w.revision,data['body_hash'],'',patch,'author',_author_names={0:'林舟'})
    assert result.payload['state_delta']['changes'][0]['subject']=='林舟·维恩'
    event=session.scalar(select(AuditEvent).where(AuditEvent.entity_id==w.id,AuditEvent.action=='author_summary_confirmed'))
    assert event.details['name_confirmations']
    from ainovel.models import CharacterObservationRecord
    person=session.scalar(select(CharacterObservationRecord).where(CharacterObservationRecord.summary_id==result.id))
    assert person.name=='林舟·维恩' and person.evidence[0]['quote']=='林舟昨夜登门。'


def test_bad_repair_keeps_edits_and_does_not_save(client,session,two_ready,session_factory,clock):
    w=two_ready;m,attempt,data=saved_failed_excerpt(session,w,session_factory,clock)
    path=f'/workflows/{w.id}/memory-recovery/2'; revision=w.revision
    fields={'expected_revision':revision,'attempt_id':attempt.id,'body_hash':data['body_hash'],'confirm':'yes','csrf_token':csrf(client,path)}
    for k,v in data['patch']['changes'][0].items(): fields[f'{k}_0']=str(v).lower() if isinstance(v,bool) else (v or '')
    fields['quote_0']='原文不存在这句话'; fields['value_0']='作者的待核对编辑'
    page=client.post(path,data=fields)
    assert page.status_code==422 and '作者的待核对编辑' in page.text and '原文不存在这句话' in page.text
    session.expire_all()
    assert w.revision==revision and m.recovery(w.id,2)


@pytest.mark.parametrize('conflict',[False,True])
def test_approved_new_character_registration_is_bounded(session,two_ready,session_factory,clock,conflict):
    from uuid import uuid4
    from test_character_candidates import summary_with_people
    from test_partial_approval_commit import ready_segment
    from ainovel.services.character_memory import CharacterMemoryService
    from ainovel.services.partial_approval import PartialApprovalService
    from ainovel.services.writing_maintenance import enable_maintenance
    w=two_ready;enable_maintenance(session,w.id,w.revision,'author')
    summary,body=summary_with_people(session,w);s=CharacterMemoryService(session)
    row=s.register(summary.id)[0];session.commit()
    assert row.entity_id is None
    if conflict:
        session.add_all([CharacterEntity(id=str(uuid4()),project_id=w.project_id,name=row.name) for _ in range(2)])
        session.commit()
    seg=ready_segment(session,w,session_factory,clock)
    PartialApprovalService(session).approve(seg.id,seg.revision,'author')
    session.expire_all()
    assert bool(row.entity_id) is (not conflict)
    assert session.query(CharacterEntity).count()==(2 if conflict else 1)


def test_review_includes_character_and_timeline_checks_without_extra_call(session,two_ready,session_factory,clock):
    from ainovel.services.writing_maintenance import enable_maintenance
    from ainovel.services.partial_approval import PartialApprovalService
    from ainovel.providers.fake import FakeProvider
    from test_orchestrator import make_orchestrator,response
    w=two_ready;enable_maintenance(session,w.id,w.revision,'author')
    s=PartialApprovalService(session);seg=s.prepare(w.id,1,w.revision,'author');s.start_review(seg.id,seg.revision,'author')
    p=FakeProvider([response({'passed':True,'issues':[],'evidence_queries':[]},50)])
    make_orchestrator(session_factory,p,clock).advance(w.id)
    assert len(p.requests)==1
    assert 'character_consistency' in p.requests[0].input_payload
    assert '时间线' in p.requests[0].system_prompt


def test_same_approval_does_not_merge_conflicting_unscoped_characters(session,two_ready,session_factory,clock):
    from uuid import uuid4
    from test_character_candidates import summary_with_people
    from test_partial_approval_commit import ready_segment
    from ainovel.models import CharacterObservationRecord,WorkflowArtifact
    from ainovel.services.character_memory import CharacterMemoryService
    from ainovel.services.partial_approval import PartialApprovalService
    from ainovel.services.writing_maintenance import enable_maintenance
    w=two_ready;enable_maintenance(session,w.id,w.revision,'author')
    summary,body=summary_with_people(session,w);s=CharacterMemoryService(session)
    first=s.register(summary.id)[0]
    # Already registered observations with incompatible explicit identities.
    first.identity='船长';session.commit()
    seg=ready_segment(session,w,session_factory,clock)
    body2=session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.workflow_id==w.id,
        WorkflowArtifact.ordinal==2,WorkflowArtifact.kind=='chapter_draft'))
    summary2=session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.workflow_id==w.id,
        WorkflowArtifact.ordinal==2,WorkflowArtifact.kind=='chapter_summary_delta'))
    second=CharacterObservationRecord(id=str(uuid4()),project_id=w.project_id,workflow_id=w.id,
        body_id=body2.id,body_hash=body2.content_hash,summary_id=summary2.id,ordinal=2,
        observation_key='other-person',name=first.name,identity='商人',evidence=[],point_ids=[],status='CANDIDATE')
    session.add(second);session.commit()
    batch=PartialApprovalService(session).approve(seg.id,seg.revision,'author');session.expire_all()
    assert first.status=='PENDING' and first.entity_id
    assert second.status=='PENDING' and second.entity_id is None
    assert session.query(CharacterEntity).count()==1
    third=CharacterObservationRecord(id=str(uuid4()),project_id=w.project_id,workflow_id=w.id,
        body_id=body2.id,body_hash=body2.content_hash,summary_id=summary2.id,ordinal=2,
        observation_key='unknown-person',name=first.name,identity='',evidence=[],point_ids=[],status='CANDIDATE')
    session.add(third);session.commit()
    s.promote_batch(batch.id,'author');session.commit()
    assert third.status=='PENDING' and third.entity_id is None
    with pytest.raises(ValueError,match='already registered'):
        s.resolve(first.id,first.revision,'CREATE',None,'author')


@pytest.mark.parametrize('legacy_changes',[None,42,{'old':'value'},[{'module':'CHARACTERS','value':'旧格式'}]])
def test_character_review_accepts_legacy_summary_fields(session,two_ready,legacy_changes):
    from ainovel.services.character_review import review_character_context
    result=review_character_context(session,two_ready,{'chapter_reports':[{'ordinal':1,'state_delta':{'changes':legacy_changes}}]})
    assert result['existing_characters']==[]
