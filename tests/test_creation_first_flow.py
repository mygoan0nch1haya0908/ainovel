from copy import deepcopy
from sqlalchemy import select
from test_orchestrator import ready_project, session_factory, clock, make_orchestrator, response
from test_draft_repair import v2_plan_payload, body_with_evidence
from ainovel.models import WorkflowArtifact, ModelAttempt, Chapter, StoryMemoryEntry, WorkflowStep
from ainovel.services.workflows import WorkflowService, DEFAULT_BUDGETS
from ainovel.services.creation_first import install
from ainovel.providers.fake import FakeProvider
import pytest


def script(count=1, conflicts=None):
    plan=v2_plan_payload()
    plan['chapters']=[dict(deepcopy(plan['chapters'][0]),ordinal=n) for n in range(1,count+1)]
    output=[response(plan,1)]
    for n in range(1,count+1):
        output.append(response({'title':'城门夜变','body':body_with_evidence(5200),
            'memory_candidates':[dict(category='FORESHADOWING',subject='警示铃',field='current_state',
                fact='警示铃响起，原因未明',quote='暗处的铃声忽然响起。',importance='high',
                future_relevance=True,confidence=.95,tier='B',active=True)]},len(output)+1))
        output.append(response({'goal':{'passed':True,'excerpt':'守卫终于让开了城门'},
            'ending_hook':{'passed':True,'excerpt':'暗处的铃声忽然响起'},
            'conflicts':conflicts or [],'auto_fixes':[]},len(output)+1))
    output.append(response({'passed':True,'issues':[],'evidence_queries':[]},len(output)+1))
    return output


def start(session,ready_project,clock,count=1):
    w=WorkflowService(session,clock=clock).start(ready_project.id,'fake','scripted',count,
        DEFAULT_BUDGETS,generation_version=2)
    install(session,w.id);session.commit()
    return w


def test_five_chapters_use_two_calls_each_and_still_need_batch_approval(session,ready_project,clock,session_factory):
    w=start(session,ready_project,clock,5)
    provider=FakeProvider(script(5));o=make_orchestrator(session_factory,provider,clock)
    assert o.advance(w.id).status=='AWAITING_PLAN_APPROVAL'
    WorkflowService(session,clock=clock).approve_plan(w.id,'author')
    result=o.run_until_blocked(w.id)
    assert result.status=='AWAITING_CONTENT_APPROVAL'
    assert len(provider.requests)==12  # plan + 5*(writer+light review) + batch review
    session.expire_all()
    assert w.model_calls_used==12
    assert session.query(ModelAttempt).count()==12
    assert not session.query(StoryMemoryEntry).count()
    assert all(c.status not in ('official','published') for c in session.query(Chapter))
    summaries=session.scalars(select(WorkflowArtifact).where(WorkflowArtifact.kind=='chapter_summary_delta')).all()
    assert len(summaries)==5 and len(summaries[0].payload['state_delta']['changes'])==1
    assert all(a.visible_char_count==5200 for a in session.scalars(select(WorkflowArtifact).where(WorkflowArtifact.kind=='chapter_draft')))


def test_only_next_scene_dependent_core_conflict_pauses(session,ready_project,clock,session_factory):
    w=start(session,ready_project,clock,2)
    provider=FakeProvider(script(2,[dict(level=4,message='人物此前已死，需要作者决定是否为伪装',depends_on_next=True,possible_intentional=True)]))
    o=make_orchestrator(session_factory,provider,clock)
    o.advance(w.id);WorkflowService(session,clock=clock).approve_plan(w.id,'author')
    assert o.run_until_blocked(w.id).status=='PAUSED_AUTHOR_CONFIRMATION'
    assert len(provider.requests)==3
    assert not WorkflowService(session,clock=clock).can_resume(w.id)
    assert session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.kind=='author_intervention'))


def test_author_intent_resumes_without_creating_a_model_attempt(client,session,ready_project,clock,session_factory):
    from test_workflow_web import csrf
    from ainovel.services.creation_first import decide
    w=start(session,ready_project,clock,2);provider=FakeProvider(script(2,[dict(level=4,message='疑似伪装',depends_on_next=True)]))
    o=make_orchestrator(session_factory,provider,clock);o.advance(w.id)
    WorkflowService(session,clock=clock).approve_plan(w.id,'author');o.run_until_blocked(w.id);session.expire_all()
    row=session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.kind=='author_intervention'))
    path=f'/workflows/{w.id}/author-decisions';count=session.query(ModelAttempt).count()
    assert client.get(path).status_code==200 and session.query(ModelAttempt).count()==count
    data=dict(expected_revision=w.revision,action='INTENTIONAL',note='这是已安排的伪装，继续调查身份。')
    url=path+f'/{row.id}/0'
    assert client.post(url,data=data).status_code==403
    data['csrf_token']=csrf(client,path)
    assert client.post(url,data=data,follow_redirects=False).status_code==303
    assert client.post(url,data=data).status_code==409
    session.expire_all()
    assert WorkflowService(session,clock=clock).can_resume(w.id)
    assert session.query(ModelAttempt).count()==count
    WorkflowService(session,clock=clock).resume(w.id);o.advance(w.id)
    assert provider.requests[-1].input_payload['author_decisions'][0]['intentional'] is True


def test_ordinary_uncertainty_reaches_batch_approval_without_author_question(session,ready_project,clock,session_factory):
    w=start(session,ready_project,clock)
    provider=FakeProvider(script(1,[dict(level=3,message='关系变化待以后确认',depends_on_next=False)]))
    o=make_orchestrator(session_factory,provider,clock);o.advance(w.id)
    WorkflowService(session,clock=clock).approve_plan(w.id,'author')
    assert o.run_until_blocked(w.id).status=='AWAITING_CONTENT_APPROVAL'
    session.expire_all()
    from ainovel.services.creation_first import open_blockers
    row=session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.kind=='author_intervention'))
    assert row is None
    assert not open_blockers(session,w.id)


def test_local_fix_and_author_undo_preserve_body_and_recheck_without_rewriting(session,ready_project,clock,session_factory,monkeypatch):
    from ainovel.services import creation_first
    from ainovel.models import WritingBatch
    calls=script(2)
    quote='城门石碑的名称写成了城们。'
    calls[1].structured['body']=quote+calls[1].structured['body'][len(quote):]
    # Restore the unchanged goal evidence after adding the fixture quotation.
    calls[1].structured['body']=quote+body_with_evidence(5200-len(quote))
    fix=dict(old='城们',new='城门',source_key='fixture-proof',quote=quote,possible_intentional=False)
    calls[2].structured['auto_fixes']=[fix]
    calls[4].structured['conflicts']=[dict(level=4,message='第二章的伪装安排',depends_on_next=True,possible_intentional=True,subjects=['主角'])]
    monkeypatch.setattr(creation_first,'canonical_fixes',lambda *args:[dict(source_key='fixture-proof',subject='城门',value='城门',field='name',unique_typo='城们')])
    w=start(session,ready_project,clock,2);p=FakeProvider(calls);o=make_orchestrator(session_factory,p,clock)
    o.advance(w.id);WorkflowService(session,clock=clock).approve_plan(w.id,'author')
    assert o.run_until_blocked(w.id).status=='PAUSED_AUTHOR_CONFIRMATION'
    session.expire_all()
    question=session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.kind=='author_intervention'))
    creation_first.decide(session,w.id,w.revision,question.id,0,'INTENTIONAL','保留伪装安排')
    WorkflowService(session,clock=clock).resume(w.id)
    assert o.run_until_blocked(w.id).status=='AWAITING_CONTENT_APPROVAL'
    session.expire_all();before_calls=w.model_calls_used;old_batch=w.candidate_batch_id
    adjustment=session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.kind=='creation_adjustments'))
    assert adjustment and '城们' not in creation_first.MemoryFirstService(session).body(w.id,1).text_content
    creation_first.undo_adjustment(session,w.id,w.revision,adjustment.id)
    session.expire_all()
    assert w.status=='PAUSED_AUTHOR_CONFIRMATION' and w.model_calls_used==before_calls
    assert session.get(WritingBatch,old_batch).status=='rejected'
    with pytest.raises(ValueError):creation_first.undo_adjustment(session,w.id,w.revision,adjustment.id)
    WorkflowService(session,clock=clock).resume(w.id)
    # Only two light checks and the existing batch review, no writer or summary call.
    again=FakeProvider([calls[2],calls[4],calls[5]])
    assert make_orchestrator(session_factory,again,clock).run_until_blocked(w.id).status=='AWAITING_CONTENT_APPROVAL'
    assert len(again.requests)==3
    session.expire_all()
    assert quote in creation_first.MemoryFirstService(session).body(w.id,1).text_content
    assert all(r.metadata['agent_role']!='chapter_writer' for r in again.requests)
    assert again.requests[1].input_payload['author_decisions'][0]['intentional'] is True


def test_repeated_temporary_character_admitted_only_after_recurrence_and_approval(session,ready_project,clock,session_factory):
    from ainovel.services.batches import BatchService
    from ainovel.models import CharacterEntity
    quote='林舟留在港口调查。';calls=script(2)
    for index in (1,3):
        calls[index].structured.update(body=quote+body_with_evidence(5200-len(quote)),memory_candidates=[dict(
            category='CHARACTERS',subject='林舟',field='current_goal',fact='留在港口调查',quote=quote,
            importance='medium',future_relevance=True,confidence=.9,tier='C',active=True)])
    w=start(session,ready_project,clock,2);p=FakeProvider(calls);o=make_orchestrator(session_factory,p,clock)
    o.advance(w.id);WorkflowService(session,clock=clock).approve_plan(w.id,'author');o.run_until_blocked(w.id)
    session.expire_all()
    summaries=session.scalars(select(WorkflowArtifact).where(WorkflowArtifact.kind=='chapter_summary_delta').order_by(WorkflowArtifact.ordinal)).all()
    assert summaries[0].payload['state_delta']['changes']==[]
    assert len(summaries[1].payload['state_delta']['changes'])==1
    assert session.query(CharacterEntity).count()==0 and session.query(StoryMemoryEntry).count()==0
    BatchService(session).approve(w.candidate_batch_id,w.base_outline_version_id)
    assert session.query(CharacterEntity).count()==1
    assert session.scalar(select(StoryMemoryEntry).where(StoryMemoryEntry.source_key.like('mf:%')))


def test_over_budget_review_never_applies_local_change(session,ready_project,clock,session_factory,monkeypatch):
    from ainovel.services import creation_first
    from ainovel.models import ChapterDraftRepair
    from dataclasses import replace
    calls=script();quote='城门石碑的名称写成了城们。'
    calls[1].structured['body']=quote+body_with_evidence(5200-len(quote))
    calls[2].structured['auto_fixes']=[dict(old='城们',new='城门',source_key='proof',quote=quote)]
    calls[2]=replace(calls[2],output_tokens=10**9)
    monkeypatch.setattr(creation_first,'canonical_fixes',lambda *a:[dict(source_key='proof',subject='城门',value='城门',field='name',unique_typo='城们')])
    w=start(session,ready_project,clock);o=make_orchestrator(session_factory,FakeProvider(calls),clock)
    o.advance(w.id);WorkflowService(session,clock=clock).approve_plan(w.id,'author')
    assert o.run_until_blocked(w.id).status=='PAUSED_ATTEMPTS'
    session.expire_all()
    assert quote in session.scalar(select(ChapterDraftRepair)).latest_payload['body']
    assert not session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.kind=='creation_adjustments'))


def test_expired_local_claim_cannot_commit_or_change_usage(session,ready_project,clock,session_factory):
    from ainovel.services.creation_first import finish_local_memory
    from ainovel.workflows.orchestrator import EXECUTABLE_WORKFLOW_STATUSES
    w=start(session,ready_project,clock);o=make_orchestrator(session_factory,FakeProvider(script()),clock)
    o.advance(w.id);WorkflowService(session,clock=clock).approve_plan(w.id,'author');o.advance(w.id);o.advance(w.id)
    service=WorkflowService(session,clock=clock)
    step=service.claim_step(w.id,EXECUTABLE_WORKFLOW_STATUSES,'local-worker',lease_seconds=1)
    count=session.query(ModelAttempt).count();clock.advance(seconds=2)
    with pytest.raises(ValueError,match='stale'):finish_local_memory(session,step,'local-worker',clock.now())
    assert session.query(ModelAttempt).count()==count
    assert not session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.kind=='chapter_summary_delta'))


def test_light_check_is_local_and_does_not_include_full_context_packet(session,ready_project,clock,session_factory):
    w=start(session,ready_project,clock);p=FakeProvider(script());o=make_orchestrator(session_factory,p,clock)
    o.advance(w.id);WorkflowService(session,clock=clock).approve_plan(w.id,'author');o.run_until_blocked(w.id)
    request=p.requests[2]
    from ainovel.models import WorkflowPromptSnapshot
    snapshot=session.scalar(select(WorkflowPromptSnapshot).where(WorkflowPromptSnapshot.workflow_id==w.id,
        WorkflowPromptSnapshot.role=='chapter_coverage_reviewer'))
    assert request.max_input_tokens<=snapshot.parameters['max_input_tokens']
    assert set(request.input_payload)<= {'ordinal','chapter_plan','draft','world_rules','active_memory','candidate_state',
        'canonical_fixes','recent_end_states','author_decisions','relevant_settings'}
    assert 'context_packet' not in request.input_payload
    assert request.input_payload['world_rules']==[{'genre':'historical fantasy','voice':'close third'}]


def test_rechecking_unchanged_body_keeps_author_intent(session,ready_project,clock,session_factory):
    from ainovel.services.creation_first import decide,effective_decisions
    from ainovel.models import ChapterDraftRepair
    conflict=dict(level=4,message='未解释的伪装',depends_on_next=True,possible_intentional=True,subjects=['主角'])
    w=start(session,ready_project,clock,2);p=FakeProvider(script(2,[conflict]));o=make_orchestrator(session_factory,p,clock)
    o.advance(w.id);WorkflowService(session,clock=clock).approve_plan(w.id,'author');o.run_until_blocked(w.id)
    session.expire_all();row=session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.kind=='author_intervention'))
    decide(session,w.id,w.revision,row.id,0,'INTENTIONAL','这是主角设计的伪装')
    summary=session.get(WorkflowStep,row.step_id)
    summary.active_artifact_id=None;summary.status='PENDING';session.commit()
    # Invalidating a check is not a textual change or a revocation of authorship.
    assert effective_decisions(session,w.id)[0][1]['status']=='INTENTIONAL'
    state=session.scalar(select(ChapterDraftRepair))
    state.latest_payload={**state.latest_payload,'body':'不同正文'};session.commit()
    assert effective_decisions(session,w.id)==[]


def test_later_conflict_does_not_block_approving_safe_prefix(session,ready_project,clock,session_factory):
    from ainovel.services.partial_approval import PartialApprovalService
    calls=script(2)
    calls[4].structured['conflicts']=[dict(level=4,message='后续主角身份未决',depends_on_next=True)]
    w=start(session,ready_project,clock,2);o=make_orchestrator(session_factory,FakeProvider(calls),clock)
    o.advance(w.id);WorkflowService(session,clock=clock).approve_plan(w.id,'author');o.run_until_blocked(w.id)
    session.expire_all();partial=PartialApprovalService(session)
    assert partial.eligibility(w.id).approvable_through==1
    with pytest.raises(ValueError):partial.prepare(w.id,2,w.revision,'author')
    segment=partial.prepare(w.id,1,w.revision,'author');partial.start_review(segment.id,segment.revision,'author')
    p=FakeProvider([response({'passed':True,'issues':[],'evidence_queries':[]},40)])
    make_orchestrator(session_factory,p,clock).run_until_blocked(w.id)
    session.expire_all()
    batch=partial.approve(segment.id,segment.revision,'author')
    assert batch.status=='approved'
    assert session.query(Chapter).filter(Chapter.status=='official').count()==1


def test_light_check_preserves_outline_hard_rules_without_full_outline(session,ready_project,clock,session_factory):
    from ainovel.models import OutlineNode
    from uuid import uuid4
    session.add(OutlineNode(id=str(uuid4()),outline_version_id=ready_project.official_outline_version_id,
        stable_key='hard-rule',parent_key=None,kind='core_prohibition',title='不得复活死者',order=2,
        status='official',payload={'rule':'死者不能复活'},author_locked=False))
    session.commit()
    w=start(session,ready_project,clock);p=FakeProvider(script());o=make_orchestrator(session_factory,p,clock)
    o.advance(w.id);WorkflowService(session,clock=clock).approve_plan(w.id,'author');o.run_until_blocked(w.id)
    assert any(r.get('title')=='不得复活死者' for r in p.requests[2].input_payload['world_rules'])


def test_only_confirmed_unambiguous_aliases_are_auto_fix_sources(session,ready_project,clock,session_factory):
    from ainovel.services.creation_first import canonical_fixes
    from ainovel.services.batches import BatchService
    from ainovel.models import CharacterEntity
    from uuid import uuid4
    calls=script();quote='林舟的别名是小舟。'
    calls[1].structured.update(body=quote+body_with_evidence(5200-len(quote)),memory_candidates=[dict(
        category='CHARACTERS',subject='林舟',field='别名',fact='小舟',quote=quote,
        importance='high',future_relevance=True,confidence=.95,tier='A',active=True)])
    w=start(session,ready_project,clock);p=FakeProvider(calls);o=make_orchestrator(session_factory,p,clock)
    o.advance(w.id);WorkflowService(session,clock=clock).approve_plan(w.id,'author');o.run_until_blocked(w.id)
    assert canonical_fixes(session,w,'小舟进入城门')==[]  # not adopted yet
    session.expire_all();BatchService(session).approve(w.candidate_batch_id,w.base_outline_version_id)
    fixes=canonical_fixes(session,w,'小舟进入城门')
    assert len(fixes)==1 and fixes[0]['canonical_alias']=='小舟' and fixes[0]['value']=='林舟'
    session.add(CharacterEntity(id=str(uuid4()),project_id=w.project_id,name='小舟'));session.commit()
    assert canonical_fixes(session,w,'小舟进入城门')==[]
