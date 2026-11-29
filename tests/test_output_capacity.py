from types import SimpleNamespace

import pytest

from ainovel.services.output_capacity import allocate_output, OutputCapacityBlocked
from test_orchestrator import ready_project, session_factory, clock, make_orchestrator
from test_partial_approval_service import two_ready, second_draft


def test_memory_capacity_tracks_source_complexity_without_short_digest_cap():
    small = allocate_output('SUMMARIZING', 16000, source_chars=1000)
    large = allocate_output('SUMMARIZING', 16000, source_chars=6000)
    assert 1200 < small < large <= 16000
    assert allocate_output('WRITING', 32000, source_chars=6000) == 32000
    assert allocate_output('PLANNING', 16000) == 16000
    assert allocate_output('SUMMARIZING', 4000, source_chars=6000) == 4000


def test_truncation_growth_is_bounded_and_never_replays_same_capacity():
    history = [{'limit':4000, 'ceiling':16000, 'truncated':True}]
    assert allocate_output('SUMMARIZING',16000,source_chars=1000,history=history)==8000
    history.insert(0, {'limit':8000,'ceiling':16000,'truncated':True})
    assert allocate_output('SUMMARIZING',16000,source_chars=1000,history=history)==16000
    history.insert(0, {'limit':16000,'ceiling':16000,'truncated':True})
    with pytest.raises(OutputCapacityBlocked):
        allocate_output('SUMMARIZING',16000,source_chars=1000,history=history)
    # Explicitly raising the ceiling permits a changed strategy, never a replay.
    assert allocate_output('SUMMARIZING',32000,source_chars=1000,history=history)==32000


def test_actual_model_output_limit_is_independent_and_can_block_replay():
    history=[{'limit':4000,'ceiling':16000,'truncated':True}]
    with pytest.raises(OutputCapacityBlocked):
        allocate_output('SUMMARIZING',16000,source_chars=6000,history=history,model_limit=4000)
    assert allocate_output('SUMMARIZING',16000,source_chars=6000,model_limit=8000)==8000


def test_intervening_error_preserves_the_larger_learned_capacity():
    assert allocate_output('SUMMARIZING',16000,source_chars=1000,
        history=[{'limit':8000,'ceiling':16000,'truncated':False},
                 {'limit':4000,'ceiling':16000,'truncated':True}])==8000


def test_real_dispatch_and_reservation_agree_and_truncation_stops(session,two_ready,session_factory,clock):
    from sqlalchemy import select
    from ainovel.services.memory_first import MemoryFirstService
    from ainovel.services.chapter_retry import authorize_chapter_retry
    from ainovel.services.workflows import WorkflowService
    from ainovel.services.output_capacity import recent_attempts
    from ainovel.providers.fake import FakeProvider
    from ainovel.providers.diagnostics import ResponseFailure, FailureReason
    from ainovel.providers.contracts import ModelResponse
    from ainovel.models import WorkflowStep, ModelAttempt, WorkflowArtifact
    w=two_ready
    MemoryFirstService(session).enable(w.id,w.revision,'author')
    saved_body=second_draft(session,w).content_hash
    authorize_chapter_retry(session,w.id,w.revision,'author',clock=clock,continue_generation=True)
    provider=FakeProvider([ResponseFailure(FailureReason.TRUNCATED,response=ModelResponse(None,None,None,900,9216,100))])
    orchestrator=make_orchestrator(session_factory,provider,clock)
    result=orchestrator.run_until_blocked(w.id)
    assert result.status in ('PAUSED_ATTEMPTS','PAUSED_PROVIDER')
    assert len(provider.requests)==1
    session.expire_all()
    step=session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,WorkflowStep.position==w.current_position))
    history=recent_attempts(session,step)
    assert history[0]['limit']==provider.requests[0].max_output_tokens
    assert history[0]['actual_output_tokens']==9216
    assert history[0]['truncated'] is True
    from ainovel.services.failure_history import clear_failure_details
    latest=session.scalar(select(ModelAttempt).where(ModelAttempt.step_id==step.id).order_by(ModelAttempt.attempt_number.desc()))
    clear_failure_details(session,w.id,attempt_id=latest.id)
    next_limit=WorkflowService(session)._step_token_budget(w,step)[1]
    assert provider.requests[0].max_output_tokens < next_limit <= 16000
    assert second_draft(session,w).content_hash==saved_body
    assert not session.scalar(select(WorkflowArtifact.id).where(WorkflowArtifact.step_id==step.id))
    next_provider=FakeProvider([ResponseFailure(FailureReason.TRUNCATED)])
    authorize_chapter_retry(session,w.id,w.revision,'author',clock=clock,continue_generation=True)
    make_orchestrator(session_factory,next_provider,clock).advance(w.id)
    assert next_provider.requests[0].max_output_tokens==next_limit
    session.expire_all()
    assert recent_attempts(session,step)[0]['actual_output_tokens'] is None
    before_calls=w.model_calls_used
    authorize_chapter_retry(session,w.id,w.revision,'author',clock=clock,continue_generation=True)
    blocked=FakeProvider([])
    make_orchestrator(session_factory,blocked,clock).advance(w.id)
    session.expire_all()
    assert not blocked.requests and w.model_calls_used==before_calls
    assert w.last_error_code=='output_capacity_exhausted'


def test_capacity_update_keeps_content_totals_and_usage(session,two_ready):
    from test_summary_budget import legacy_summary
    from ainovel.services.output_capacity import update_output_capacity,capacity_status
    w=two_ready;legacy_summary(session,w)
    body_hash=second_draft(session,w).content_hash
    before=(w.status,w.current_position,w.model_calls_used,w.actual_input_tokens,w.actual_output_tokens,
            w.total_input_token_limit,w.total_output_token_limit)
    update_output_capacity(session,w.id,w.revision,16000,'author')
    assert before==(w.status,w.current_position,w.model_calls_used,w.actual_input_tokens,w.actual_output_tokens,
                    w.total_input_token_limit,w.total_output_token_limit)
    assert body_hash==second_draft(session,w).content_hash
    status=capacity_status(session,w)
    assert status['ceiling']==16000 and 1200<status['selected']<=16000


def test_insufficient_total_budget_pauses_without_shrinking_output(session,two_ready,session_factory,clock):
    from ainovel.services.memory_first import MemoryFirstService
    from ainovel.services.chapter_retry import authorize_chapter_retry
    from ainovel.providers.fake import FakeProvider
    w=two_ready;MemoryFirstService(session).enable(w.id,w.revision,'author')
    authorize_chapter_retry(session,w.id,w.revision,'author',clock=clock,continue_generation=True)
    w.total_output_token_limit=w.actual_output_tokens+1000
    session.commit()
    provider=FakeProvider([])
    result=make_orchestrator(session_factory,provider,clock).advance(w.id)
    assert result.status=='PAUSED_ATTEMPTS' and not provider.requests
    session.expire_all()
    assert w.summarizer_output_tokens==16000


def test_capacity_web_has_next_action_and_saves_without_calls(client,session,two_ready):
    from test_summary_budget import legacy_summary
    from test_workflow_web import csrf
    from ainovel.models import ModelAttempt
    w=two_ready;legacy_summary(session,w)
    path=f'/workflows/{w.id}'
    before=session.query(ModelAttempt).count()
    page=client.get(path)
    assert page.status_code==200 and '输出容量与恢复' in page.text
    assert '保留已有正文，继续生成' in page.text
    data={'expected_revision':w.revision,'limit':16000}
    assert client.post(path+'/output-capacity',data=data).status_code==403
    data['csrf_token']=csrf(client,path)
    result=client.post(path+'/output-capacity',data=data,follow_redirects=False)
    assert result.status_code==303
    session.expire_all()
    assert w.summarizer_output_tokens==16000 and session.query(ModelAttempt).count()==before
    assert client.post(path+'/output-capacity',data=data).status_code==409


def test_failure_diagnostics_separate_completion_from_visible_and_reasoning_tokens():
    from ainovel.providers.llm_diagnostic import diagnose,public_diagnostic
    raw={'error_code':'response_truncated','finish_reason':'length','http_status':200,
         'visible_output_chars':18,'reasoning_tokens':2000,
         'usage':{'prompt_tokens':900,'completion_tokens':4000,'total_tokens':4900}}
    result=public_diagnostic(diagnose({},raw))
    assert result['error_category']=='output_limit' and result['finish_reason']=='length'
    assert result['completion_tokens']==4000 and result['reasoning_tokens']==2000
    assert result['visible_output_chars']==18
    assert public_diagnostic(diagnose({},{}))['reasoning_tokens'] is None


def test_initial_plan_capacity_update_and_exhausted_recovery_do_not_require_a_plan(session,ready_project,session_factory,clock):
    from sqlalchemy import select
    from ainovel.services.workflows import WorkflowService,DEFAULT_BUDGETS
    from ainovel.services.output_capacity import update_output_capacity
    from test_summary_budget import legacy_summary
    from test_orchestrator import response,plan_payload
    from ainovel.models import WorkflowStep
    from ainovel.providers.fake import FakeProvider
    service=WorkflowService(session,clock=clock)
    w=service.start(ready_project.id,'fake','test-model',2,DEFAULT_BUDGETS)
    legacy_summary(session,w,characters=False)
    step=session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,WorkflowStep.kind=='PLANNING'))
    step.status='PAUSED';step.attempt_count=2;w.status='PAUSED_ATTEMPTS'
    session.commit()
    assert not service.can_resume(w.id)
    update_output_capacity(session,w.id,w.revision,8000,'author')
    assert service.can_resume(w.id)
    before=w.model_calls_used
    service.resume(w.id)
    assert w.model_calls_used==before and step.attempt_count==2
    provider=FakeProvider([response(plan_payload(2),1)])
    orchestrator=make_orchestrator(session_factory,provider,clock)
    orchestrator._provider_resolver=SimpleNamespace(resolve=lambda *a,**k:provider)
    assert orchestrator.advance(w.id).status=='AWAITING_PLAN_APPROVAL'
    assert len(provider.requests)==1 and provider.requests[0].max_output_tokens==8000


def test_model_capacity_caps_reservation_as_well_as_request(session,two_ready):
    from sqlalchemy import select
    from ainovel.models import WorkflowStep,WorkflowPromptSnapshot
    from test_summary_budget import legacy_summary
    from ainovel.services.workflows import WorkflowService
    from ainovel.services.chapter_retry import authorize_chapter_retry
    w=two_ready;legacy_summary(session,w,output_limit=4000)
    w.summarizer_output_tokens=16000
    w.total_output_token_limit=w.actual_output_tokens+4000
    session.commit()
    step=session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,WorkflowStep.position==w.current_position))
    assert WorkflowService(session)._step_token_budget(w,step)[1]==4000
    authorize_chapter_retry(session,w.id,w.revision,'author',continue_generation=True)
    assert w.status=='GENERATING_CHAPTERS'


def test_coverage_capacity_updates_only_coverage_snapshot_and_can_continue(session,ready_project,session_factory,clock):
    from sqlalchemy import select
    from test_continue_generation import stopped,coverage
    from test_summary_budget import legacy_summary
    from test_orchestrator import response
    from ainovel.models import WorkflowPromptSnapshot
    from ainovel.services.output_capacity import update_output_capacity,capacity_status
    from ainovel.services.chapter_retry import authorize_chapter_retry
    from ainovel.providers.fake import FakeProvider
    w=stopped(session,ready_project,session_factory,clock)
    legacy_summary(session,w,characters=False)
    old_review=w.reviewer_output_tokens
    update_output_capacity(session,w.id,w.revision,16000,'author')
    status=capacity_status(session,w)
    assert status['kind']=='VALIDATING_CHAPTER' and status['selected']==16000
    review=session.scalar(select(WorkflowPromptSnapshot).where(WorkflowPromptSnapshot.workflow_id==w.id,
        WorkflowPromptSnapshot.role=='batch_reviewer'))
    assert w.reviewer_output_tokens==old_review==review.parameters['max_output_tokens']
    authorize_chapter_retry(session,w.id,w.revision,'author',clock=clock,continue_generation=True)
    provider=FakeProvider([response(coverage(),7)])
    orchestrator=make_orchestrator(session_factory,provider,clock)
    orchestrator._provider_resolver=SimpleNamespace(resolve=lambda *a,**k:provider)
    result=orchestrator.advance(w.id)
    assert result.completed_step=='VALIDATING_CHAPTER'
    assert len(provider.requests)==1 and provider.requests[0].max_output_tokens==16000


def test_context_overflow_allows_lowering_capacity_and_preserves_unused_grant(client,session,two_ready,session_factory,clock):
    from test_summary_budget import legacy_summary
    from test_orchestrator import response
    from ainovel.services.memory_first import MemoryFirstService
    from ainovel.services.output_capacity import update_output_capacity
    from ainovel.services.chapter_retry import authorize_chapter_retry
    from ainovel.services.workflows import WorkflowService
    from ainovel.providers.fake import FakeProvider
    from ainovel.providers.contracts import ProviderCapabilities
    w=two_ready;legacy_summary(session,w,characters=False,context_limit=14000,output_limit=12000)
    MemoryFirstService(session).enable(w.id,w.revision,'author')
    update_output_capacity(session,w.id,w.revision,12000,'author')
    authorize_chapter_retry(session,w.id,w.revision,'author',clock=clock,continue_generation=True)
    class NarrowProvider(FakeProvider):
        def capabilities(self,model):
            return ProviderCapabilities(14000,12000,True,True,True,False)
    provider=NarrowProvider([response({'changes':[]},1)])
    orchestrator=make_orchestrator(session_factory,provider,clock)
    orchestrator._provider_resolver=SimpleNamespace(resolve=lambda *a,**k:provider)
    before=w.model_calls_used
    assert orchestrator.advance(w.id).status=='PAUSED_CONTEXT_OVERFLOW'
    session.expire_all()
    assert w.model_calls_used==before and not provider.requests
    page=client.get(f'/workflows/{w.id}')
    assert f'action="/workflows/{w.id}/output-capacity"' in page.text
    update_output_capacity(session,w.id,w.revision,4000,'author')
    WorkflowService(session,clock=clock).resume(w.id)
    assert orchestrator.advance(w.id).completed_step=='SUMMARIZING'
    assert len(provider.requests)==1 and provider.requests[0].max_output_tokens==4000


def test_planner_context_pause_preserves_unspent_capacity_retry(session,ready_project,session_factory,clock):
    from sqlalchemy import select
    from test_summary_budget import legacy_summary
    from test_orchestrator import response,plan_payload
    from ainovel.models import WorkflowStep
    from ainovel.services.workflows import WorkflowService,DEFAULT_BUDGETS
    from ainovel.services.output_capacity import update_output_capacity
    from ainovel.providers.fake import FakeProvider
    from ainovel.providers.contracts import ProviderCapabilities
    service=WorkflowService(session,clock=clock)
    w=service.start(ready_project.id,'fake','test-model',2,DEFAULT_BUDGETS)
    legacy_summary(session,w,characters=False,context_limit=9500,output_limit=8000)
    step=session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,WorkflowStep.kind=='PLANNING'))
    step.status='PAUSED';step.attempt_count=2;w.status='PAUSED_ATTEMPTS';session.commit()
    update_output_capacity(session,w.id,w.revision,8000,'author')
    service.resume(w.id)
    class NarrowProvider(FakeProvider):
        def capabilities(self,model): return ProviderCapabilities(9500,8000,True,True,True,False)
    provider=NarrowProvider([response(plan_payload(2),1)])
    orchestrator=make_orchestrator(session_factory,provider,clock)
    orchestrator._provider_resolver=SimpleNamespace(resolve=lambda *a,**k:provider)
    assert orchestrator.advance(w.id).status=='PAUSED_CONTEXT_OVERFLOW'
    assert not provider.requests
    session.expire_all()
    update_output_capacity(session,w.id,w.revision,4000,'author')
    assert service.can_resume(w.id)
    service.resume(w.id)
    assert orchestrator.advance(w.id).status=='AWAITING_PLAN_APPROVAL'
    assert len(provider.requests)==1
