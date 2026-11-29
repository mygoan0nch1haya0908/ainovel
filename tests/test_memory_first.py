import json
from copy import deepcopy
from hashlib import sha256

import pytest
from sqlalchemy import select
from test_orchestrator import ready_project, session_factory, clock, make_orchestrator, response
from test_partial_approval_service import two_ready, second_draft
from ainovel.context import ConservativeEstimator
from ainovel.models import StoryMemoryEntry, WorkflowPromptSnapshot, WorkflowStep, WorkflowArtifact, ModelAttempt


def change(**values):
    return {'module':'CHARACTERS','subject':'林舟','field':'status','value':'左肩受伤',
            'quote':'林舟左肩受伤。','active':True,**values}


def test_approved_short_alias_retrieves_current_fields_without_future_or_ambiguous_aliases(
    session, two_ready, session_factory, clock,
):
    from uuid import uuid4
    from test_partial_approval_commit import ready_segment
    from ainovel.models import Chapter, CharacterEntity
    from ainovel.services.memory_first import MemoryFirstService
    from ainovel.services.partial_approval import PartialApprovalService

    w = two_ready
    segment = ready_segment(session, w, session_factory, clock)
    PartialApprovalService(session).approve(segment.id, segment.revision, 'author')
    chapter = session.scalar(select(Chapter).where(
        Chapter.project_id == w.project_id, Chapter.official_chapter_number == 1))
    person = CharacterEntity(id=str(uuid4()), project_id=w.project_id, name='林舟·维恩')
    session.add(person)
    session.flush()
    ref = {'source_id': chapter.id, 'content_hash': sha256(chapter.body.encode()).hexdigest()}

    def add(field, value, *, stored_id=person.id, **dates):
        key = str(uuid4())
        session.add(StoryMemoryEntry(
            id=key, project_id=w.project_id, source_key=f'mf:{key}', kind='fact', scope='global',
            text=json.dumps({'module': 'CHARACTERS', 'subject': person.name, 'field': field,
                             'value': value, 'active': True, 'entity_id': stored_id}, ensure_ascii=False),
            source_refs=[ref], state_scope='official', audience='narratable', effective_from=2, **dates,
        ))

    add('alias', '小舟', reveal_from=3)
    add('status', '左肩受伤', stored_id=None)
    add('secret', '未来揭露', reveal_from=5)
    add('location', '旧位置', effective_until=2)
    session.commit()
    memory = MemoryFirstService(session)
    assert memory.active(w.project_id, '小舟回到城门', before=2) == []
    selected = memory.active(w.project_id, '小舟回到城门', before=3)
    assert {entry['field']: entry['value'] for entry in selected} == {'alias': '小舟', 'status': '左肩受伤'}
    assert {entry['entity_id'] for entry in selected} == {person.id}

    session.add(CharacterEntity(id=str(uuid4()), project_id=w.project_id, name='小舟'))
    session.commit()
    assert memory.active(w.project_id, '小舟回到城门', before=3) == []


def test_memory_patch_rejects_duplicates_and_unbounded_data():
    from ainovel.agents.memory_first import MemoryPatch
    for changes in ([change(),change()], [change(value='字'*161)], [change(module='DEBUG')]):
        with pytest.raises(ValueError): MemoryPatch.model_validate({'changes':changes})


def test_digest_is_local_short_and_optional_and_keeps_full_patch():
    from ainovel.agents.memory_first import MemoryPatch, render_digest
    patch=MemoryPatch(changes=[change(),change(module='FORESHADOWING',subject='失踪信件',field='status',value='尚未找到')])
    before=patch.model_dump()
    digest=render_digest(patch)
    assert '人物变化' in digest and '左肩受伤' in digest and '伏笔' in digest
    assert ConservativeEstimator().estimate(digest)<=600
    assert render_digest(patch,enabled=False)==''
    assert patch.model_dump()==before


def test_digest_never_grows_with_long_chapter_and_fixed_sections():
    from ainovel.agents.memory_first import MemoryPatch, render_digest
    changes=[change(subject=f'人物{i}',value='状态变化'*25) for i in range(24)]
    digest=render_digest(MemoryPatch(changes=changes))
    assert ConservativeEstimator().estimate(digest)<=1000
    for heading in ('核心事件','人物变化','新增信息','伏笔','章节结束状态'):
        assert heading in digest


def test_enable_preserves_content_usage_and_rejects_stale_update(session,two_ready):
    from ainovel.services.memory_first import MemoryFirstService
    w=two_ready; body=deepcopy(second_draft(session,w).payload)
    before=(w.status,w.current_position,w.model_calls_used,w.actual_input_tokens,w.actual_output_tokens)
    revision=w.revision
    MemoryFirstService(session).enable(w.id,revision,'author',digest_enabled=False)
    assert before==(w.status,w.current_position,w.model_calls_used,w.actual_input_tokens,w.actual_output_tokens)
    assert second_draft(session,w).payload==body
    assert w.summarizer_output_tokens==16000
    snap=session.scalar(select(WorkflowPromptSnapshot).where(WorkflowPromptSnapshot.workflow_id==w.id,WorkflowPromptSnapshot.role=='chapter_summarizer'))
    assert snap.parameters['memory_first_v1'] is True and snap.parameters['digest_enabled'] is False
    with pytest.raises(ValueError): MemoryFirstService(session).enable(w.id,revision,'author')


def test_patch_requires_body_evidence_and_cannot_write_formal_memory(session,two_ready):
    from ainovel.agents.memory_first import MemoryPatch
    from ainovel.services.memory_first import MemoryFirstService
    w=two_ready;s=MemoryFirstService(session)
    s.enable(w.id,w.revision,'author')
    with pytest.raises(ValueError): s.materialize(w.id,2,MemoryPatch(changes=[change()]))
    body=second_draft(session,w); quote=body.payload['body'][:2]
    result=s.materialize(w.id,2,MemoryPatch(changes=[change(subject=quote,value='出现',quote=quote)]))
    assert result.state_delta['_memory_version']==1
    assert not session.query(StoryMemoryEntry).count()


def test_memory_request_excludes_stage_outline_and_timeout_failure_stops_once(session,two_ready,session_factory,clock):
    from ainovel.services.memory_first import MemoryFirstService
    from ainovel.services.chapter_retry import authorize_chapter_retry
    from ainovel.providers.fake import FakeProvider
    from ainovel.providers.diagnostics import ResponseFailure,FailureReason
    w=two_ready;s=MemoryFirstService(session);s.enable(w.id,w.revision,'author')
    authorize_chapter_retry(session,w.id,w.revision,'author',clock=clock,continue_generation=True)
    provider=FakeProvider([ResponseFailure(FailureReason.TRUNCATED)])
    result=make_orchestrator(session_factory,provider,clock).run_until_blocked(w.id)
    assert result.status in ('PAUSED_PROVIDER','PAUSED_ATTEMPTS')
    assert len(provider.requests)==1
    request=provider.requests[0]
    assert 1200 < request.max_output_tokens <= w.summarizer_output_tokens
    assert 'stage' not in request.input_payload and 'outline_constraints' not in json.dumps(request.input_payload)
    assert 'changes' in request.output_schema['properties'] and 'summary' not in request.output_schema['properties']
    session.expire_all()
    assert not session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.workflow_id==w.id,
        WorkflowArtifact.kind=='chapter_summary_delta',WorkflowArtifact.ordinal==2))


@pytest.mark.parametrize('field', ['status', '当前状态'])
def test_successful_patch_has_no_digest_call_and_next_writer_gets_state(session,two_ready,session_factory,clock,field):
    from ainovel.services.memory_first import MemoryFirstService
    from ainovel.services.chapter_retry import authorize_chapter_retry
    from ainovel.providers.fake import FakeProvider
    w=two_ready;s=MemoryFirstService(session);s.enable(w.id,w.revision,'author',digest_enabled=False)
    body=second_draft(session,w);quote=body.text_content[:10]
    authorize_chapter_retry(session,w.id,w.revision,'author',clock=clock,continue_generation=True)
    provider=FakeProvider([response({'changes':[change(subject=quote[:2],quote=quote,field=field)]},10)])
    orchestrator=make_orchestrator(session_factory,provider,clock)
    result=orchestrator.advance(w.id)
    assert result.completed_step=='SUMMARIZING'
    assert len(provider.requests)==1
    session.expire_all()
    artifact=session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.workflow_id==w.id,
        WorkflowArtifact.kind=='chapter_summary_delta',WorkflowArtifact.ordinal==2))
    assert artifact.payload['summary']==''
    assert artifact.payload['state_delta']['changes'][0]['value']=='左肩受伤'
    assert artifact.payload['state_delta']['changes'][0]['field']==field
    assert not session.query(StoryMemoryEntry).count()
    step=session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,WorkflowStep.ordinal==3,WorkflowStep.kind=='WRITING'))
    request=orchestrator._build_request(step)
    assert len(request.input_payload['previous_candidate_summaries'])==2
    assert request.input_payload['candidate_state'][0]['value']=='左肩受伤'
    assert request.input_payload['candidate_state'][0]['field']==field
    assert 'FAILED' not in json.dumps(request.input_payload)


def test_approval_updates_current_field_once_and_search_only_official(session,two_ready,session_factory,clock):
    from ainovel.services.memory_first import MemoryFirstService
    from ainovel.services.partial_approval import PartialApprovalService
    from test_partial_approval_commit import ready_segment
    w=two_ready;s=MemoryFirstService(session);s.enable(w.id,w.revision,'author',digest_enabled=False)
    subject=second_draft(session,w).text_content[:2]
    assert s.search_passages(w.project_id,subject)==[]
    for ordinal,value in ((1,'左肩受伤'),(2,'已痊愈')):
        body=s.body(w.id,ordinal)
        PartialApprovalService(session).confirm_summary(w.id,ordinal,w.revision,body.content_hash,'',
            {'_memory_version':1,'changes':[change(subject=subject,value=value,quote=body.text_content[:10])]},'author')
    assert session.query(StoryMemoryEntry).count()==0
    segment=ready_segment(session,w,session_factory,clock)
    batch=PartialApprovalService(session).approve(segment.id,segment.revision,'author')
    s.promote_batch(batch.id);s.promote_batch(batch.id)
    rows=list(session.scalars(select(StoryMemoryEntry).where(StoryMemoryEntry.source_key.like('mf:%'))))
    assert len(rows)==1 and json.loads(rows[0].text)['value']=='已痊愈'
    assert s.active(w.project_id,subject,before=2)==[]
    assert s.active(w.project_id,subject,before=3)[0]['value']=='已痊愈'
    assert len(s.search_passages(w.project_id,subject))==2
    assert all(len(r['excerpt'])<=442 for r in s.search_passages(w.project_id,subject))


def test_resolved_patch_is_archived_and_not_reactivated_by_replay(session,two_ready,session_factory,clock):
    from ainovel.services.memory_first import MemoryFirstService
    from ainovel.services.partial_approval import PartialApprovalService
    from test_partial_approval_commit import ready_segment
    w=two_ready;s=MemoryFirstService(session);s.enable(w.id,w.revision,'author')
    for ordinal,active in ((1,True),(2,False)):
        body=s.body(w.id,ordinal)
        PartialApprovalService(session).confirm_summary(w.id,ordinal,w.revision,body.content_hash,'',
            {'_memory_version':1,'changes':[change(module='FORESHADOWING',subject='失踪信件',active=active,quote=body.text_content[:10])]},'author')
    assert s.candidate_state(w.id,3)[0]['active'] is False
    segment=ready_segment(session,w,session_factory,clock)
    batch=PartialApprovalService(session).approve(segment.id,segment.revision,'author')
    s.promote_batch(batch.id)
    assert s.active(w.project_id,'失踪信件')==[]
    assert session.scalar(select(StoryMemoryEntry).where(StoryMemoryEntry.source_key.like('mf:%'))).state_scope=='archive'


def test_digest_empty_allowed_but_unbounded_or_invalid_patch_rejected():
    from ainovel.agents.memory_first import StoredMemory
    assert StoredMemory(summary='',state_delta={'_memory_version':1,'changes':[]}).summary==''
    with pytest.raises(ValueError): StoredMemory(summary='汉'*2000,state_delta={'_memory_version':1,'changes':[]})
    with pytest.raises(ValueError): StoredMemory(summary='',state_delta={'_memory_version':1,'changes':[],'debug':'no'})


def test_settings_and_manual_recovery_are_local_versioned_and_csrf_protected(client,session,two_ready):
    from ainovel.services.memory_first import policy
    from test_workflow_web import csrf
    w=two_ready;path=f'/workflows/{w.id}';count=session.query(ModelAttempt).count()
    data={'expected_revision':w.revision}
    assert client.post(path+'/memory-first',data=data).status_code==403
    data['csrf_token']=csrf(client,path)
    assert client.post(path+'/memory-first',data=data,follow_redirects=False).status_code==303
    assert client.post(path+'/memory-first',data=data,follow_redirects=False).status_code==409
    session.expire_all()
    page=client.get(path+'/partial-review')
    assert '人工补齐变化事实' in page.text
    data={'expected_revision':w.revision,'csrf_token':csrf(client,path),'ordinal':2,
          'body_hash':second_draft(session,w).content_hash,'changes':'[]','confirm':'yes'}
    assert client.post(path+'/memory-first/manual',data=data,follow_redirects=False).status_code==422
    data['confirm_no_changes']='yes'
    assert client.post(path+'/memory-first/manual',data=data,follow_redirects=False).status_code==303
    session.expire_all()
    assert w.status=='PAUSED_AUTHOR_CONFIRMATION' and session.query(ModelAttempt).count()==count
    assert policy(session, w.id)['digest_enabled'] is False
    assert '本批仅保存结构化记忆' in client.get(path+'/partial-review').text


def test_scoped_memory_first_preview_and_full_batch_keep_existing_approval(session,ready_project,session_factory,clock):
    from test_scoped_context_selection import scoped_fixture
    from ainovel.services.memory_first import MemoryFirstService
    from ainovel.services.scoped_context import ScopedContextService
    from ainovel.services.context_policy import ContextPolicyService
    from ainovel.services.workflows import WorkflowService
    from ainovel.providers.demo import DemoFakeProvider
    w,step,card,_=scoped_fixture(session,ready_project,3)
    preview=ScopedContextService(session).preview(w.id,step.id,card_id=card.id)
    ContextPolicyService(session).activate(w.id,card.id,preview.preview_fingerprint,'author')
    MemoryFirstService(session).install(w,digest_enabled=False);session.commit()
    o=make_orchestrator(session_factory,DemoFakeProvider(),clock)
    o.advance(w.id);WorkflowService(session,clock=clock).approve_plan(w.id,'author')
    result=o.run_until_blocked(w.id)
    assert result.status=='AWAITING_CONTENT_APPROVAL'
    session.expire_all()
    summary=session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,WorkflowStep.kind=='SUMMARIZING'))
    request=ScopedContextService(session).build_request(w.id,summary.id,timeout_seconds=600)
    assert request.output_schema['title']=='MemoryPatch' and 1200 < request.max_output_tokens <= w.summarizer_output_tokens
    assert 'stage' not in request.input_payload and request.timeout_seconds==600
    assert session.query(StoryMemoryEntry).filter(StoryMemoryEntry.source_key.like('mf:%')).count()==0


def test_known_identity_coalesces_name_and_id_but_distinguishes_same_names(session,two_ready):
    from uuid import uuid4
    from ainovel.models import CharacterEntity
    from ainovel.agents.memory_first import MemoryPatch
    from ainovel.services.memory_first import MemoryFirstService
    from ainovel.services.character_memory import CharacterMemoryService
    w=two_ready;s=MemoryFirstService(session);s.enable(w.id,w.revision,'author')
    CharacterMemoryService(session).install_snapshot(w.id);session.commit()
    body=s.body(w.id,2);name=body.text_content[:2];quote=body.text_content[:10]
    first=CharacterEntity(id=str(uuid4()),project_id=w.project_id,name=name)
    session.add(first);session.commit()
    result=s.materialize(w.id,2,MemoryPatch(changes=[change(subject=name,quote=quote)]))
    assert result.state_delta['changes'][0]['entity_id']==first.id
    second=CharacterEntity(id=str(uuid4()),project_id=w.project_id,name=name)
    session.add(second);session.commit()
    with pytest.raises(ValueError): s.materialize(w.id,2,MemoryPatch(changes=[change(subject=name,quote=quote)]))
    result=s.materialize(w.id,2,MemoryPatch(changes=[change(subject=name,quote=quote,entity_id=e.id) for e in (first,second)]))
    assert {o.entity_id for o in result.character_observations}=={first.id,second.id}


def test_scoped_mode_does_not_read_history_automatically(session,ready_project,session_factory,clock,monkeypatch):
    from test_scoped_context_selection import scoped_fixture
    from ainovel.services.scoped_context import ScopedContextService
    from ainovel.services.memory_first import MemoryFirstService
    w,step,card,_=scoped_fixture(session,ready_project,3)
    MemoryFirstService(session).install(w);session.commit()
    def forbidden(*args): raise AssertionError('implicit historical prose read')
    monkeypatch.setattr(ScopedContextService,'_history',forbidden)
    selected=ScopedContextService(session).select(w.id,step.id,card_id=card.id)
    assert selected.optional==[]
    assert len([i for i in selected.required if i['kind'] in ('summary','candidate_summary')])<=2


def test_later_character_binding_migrates_current_field_without_duplicate(session,two_ready,session_factory,clock):
    from uuid import uuid4
    from ainovel.models import CharacterEntity
    from ainovel.services.memory_first import MemoryFirstService
    from ainovel.services.partial_approval import PartialApprovalService
    from ainovel.providers.fake import FakeProvider
    w=two_ready;s=MemoryFirstService(session);s.enable(w.id,w.revision,'author')
    approvals=PartialApprovalService(session)
    name=s.body(w.id,1).text_content[:2]
    entity=None
    for ordinal,value in ((1,'受伤'),(2,'痊愈')):
        if ordinal==2:
            entity=CharacterEntity(id=str(uuid4()),project_id=w.project_id,name=name)
            session.add(entity);session.commit()
        body=s.body(w.id,ordinal)
        approvals.confirm_summary(w.id,ordinal,w.revision,body.content_hash,'',{'_memory_version':1,
            'changes':[change(subject=name,quote=body.text_content[:10],value=value,entity_id=entity.id if entity else None)]},'author')
        seg=approvals.prepare(w.id,ordinal,w.revision,'author')
        approvals.start_review(seg.id,seg.revision,'author')
        provider=FakeProvider([response({'passed':True,'issues':[],'evidence_queries':[]},50)])
        assert make_orchestrator(session_factory,provider,clock).run_until_blocked(w.id).status=='AWAITING_CONTENT_APPROVAL'
        session.expire_all();approvals.approve(seg.id,seg.revision,'author');session.expire_all()
    values=s.active(w.project_id,name)
    assert len(values)==1 and values[0]['value']=='痊愈' and values[0]['entity_id']==entity.id
    assert session.query(StoryMemoryEntry).filter(StoryMemoryEntry.source_key.like('mf:%')).count()==1


def test_ambiguous_input_pauses_and_releases_claim_without_provider_call(session,two_ready,session_factory,clock):
    from uuid import uuid4
    from ainovel.services.workflows import WorkflowService
    from ainovel.models import CharacterEntity
    from ainovel.services.memory_first import MemoryFirstService
    from ainovel.services.partial_approval import PartialApprovalService
    from ainovel.providers.fake import FakeProvider
    w=two_ready;s=MemoryFirstService(session);s.enable(w.id,w.revision,'author')
    body=s.body(w.id,2);name=body.text_content[:2]
    PartialApprovalService(session).confirm_summary(w.id,2,w.revision,body.content_hash,'',
        {'_memory_version':1,'changes':[change(subject=name,quote=body.text_content[:10])]},'author')
    session.add_all([CharacterEntity(id=str(uuid4()),project_id=w.project_id,name=name) for _ in range(2)])
    session.commit()
    WorkflowService(session,clock=clock).resume(w.id)
    provider=FakeProvider([])
    result=make_orchestrator(session_factory,provider,clock).advance(w.id)
    assert result.status=='PAUSED_CONTEXT_OVERFLOW' and provider.requests==[]
    session.expire_all()
    step=session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,WorkflowStep.position==w.current_position))
    assert step.lease_owner is None and step.status!='RUNNING'
