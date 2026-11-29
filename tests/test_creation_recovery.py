import json
from hashlib import sha256

import pytest
from sqlalchemy import select
from test_orchestrator import ready_project, session_factory, clock, make_orchestrator
from test_partial_approval_service import two_ready, second_draft
from test_memory_evidence_recovery import failed_memory, item
from ainovel.models import WorkflowArtifact, WorkflowStep, StoryMemoryEntry, ModelAttempt
from ainovel.services.memory_first import MemoryFirstService
from ainovel.services.creation_first import install
from ainovel.services.workflows import WorkflowService
from ainovel.providers.fake import FakeProvider


def saved_patch(session, w, factory, clock):
    service, attempt = failed_memory(session, w, factory, clock)
    install(session, w.id)
    body = second_draft(session, w)
    row = session.scalar(select(WorkflowArtifact).where(
        WorkflowArtifact.workflow_id == w.id, WorkflowArtifact.kind == 'memory_patch_recovery'))
    data = {**row.payload, 'patch': {'changes': [
        item(quote=body.text_content[:30]),
        item(module='CHARACTERS', subject='未核实全名', field='identity', quote=body.text_content[:30]),
    ]}}
    row.payload = data
    row.content_hash = sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    session.commit()
    return service, attempt


def test_recovery_reuses_valid_facts_quarantines_uncertain_and_prepares_writing(session, two_ready, session_factory, clock):
    w = two_ready; service, attempt = saved_patch(session, w, session_factory, clock)
    before = (w.model_calls_used, session.query(ModelAttempt).count(), second_draft(session,w).content_hash)
    result = service.recover_creation_first(w.id, 2, w.revision, attempt.id)
    session.expire_all()
    assert len(result.payload['state_delta']['changes']) == 1
    assert result.payload['summary'] == ''
    pending = session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.kind == 'memory_recovery_report'))
    assert pending.payload['pending'][0]['change']['subject'] == '未核实全名'
    assert not session.query(StoryMemoryEntry).count()
    assert before == (w.model_calls_used, session.query(ModelAttempt).count(), second_draft(session,w).content_hash)
    assert WorkflowService(session,clock=clock).can_resume(w.id)
    WorkflowService(session,clock=clock).resume(w.id)
    step = session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id, WorkflowStep.position==w.current_position))
    assert step.kind == 'WRITING' and step.ordinal == 3 and step.status == 'PENDING'
    with pytest.raises(ValueError): service.recover_creation_first(w.id,2,w.revision,attempt.id)


def test_resumed_legacy_memory_finishes_locally_without_provider(session, two_ready, session_factory, clock):
    from ainovel.services.chapter_retry import authorize_chapter_retry
    w = two_ready; service, attempt = saved_patch(session,w,session_factory,clock)
    before=w.model_calls_used
    authorize_chapter_retry(session,w.id,w.revision,'author',clock=clock,continue_generation=True)
    provider=FakeProvider([])
    make_orchestrator(session_factory,provider,clock).advance(w.id)
    session.expire_all()
    step=session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,WorkflowStep.position==w.current_position))
    assert step.kind=='WRITING' and step.ordinal==3
    assert not provider.requests and w.model_calls_used==before
    from test_creation_first_flow import script
    writer=FakeProvider(script(3)[1:])  # only remaining three chapters and batch review
    result=make_orchestrator(session_factory,writer,clock).run_until_blocked(w.id)
    assert result.status=='AWAITING_CONTENT_APPROVAL'
    assert len(writer.requests)==7
    assert not session.query(StoryMemoryEntry).count()


def test_recovery_page_exposes_local_action_then_result_and_next_action(client, session, two_ready, session_factory, clock):
    from test_workflow_web import csrf
    w=two_ready;service,attempt=saved_patch(session,w,session_factory,clock)
    path=f'/workflows/{w.id}/memory-recovery/2'
    review = client.get(f'/workflows/{w.id}/partial-review')
    assert f'href="{path}">整理已有结果，继续原计划' in review.text
    assert f'action="/workflows/{w.id}/continue-generation"' not in review.text
    page=client.get(path)
    assert '/automatic' in page.text and '自动整理' in page.text
    data={'csrf_token':csrf(client,path),'expected_revision':w.revision,'attempt_id':attempt.id,'body_hash':service.recovery(w.id,2)['body_hash']}
    assert client.post(path+'/automatic',data={**data,'expected_revision':w.revision-1}).status_code==409
    result=client.post(path+'/automatic',data=data)
    assert result.status_code==200 and '已整理' in result.text and '待核实' in result.text
    assert f'/workflows/{w.id}/resume' in result.text
    assert client.get(path).status_code==200  # old bookmark remains useful after recovery
    page=client.get(f'/workflows/{w.id}/partial-review')
    assert page.status_code==200 and f'/workflows/{w.id}/resume' in page.text
    assert '查看自动整理结果' in page.text
    assert client.get(path+'?edit=1').status_code==200


def test_pending_can_be_explicitly_verified_without_rewriting_body(client,session,two_ready,session_factory,clock):
    from test_workflow_web import csrf
    w=two_ready;service,attempt=saved_patch(session,w,session_factory,clock)
    saved=service.recovery(w.id,2)
    service.recover_creation_first(w.id,2,w.revision,attempt.id)
    path=f'/workflows/{w.id}/memory-recovery/2'
    data={'csrf_token':csrf(client,path),'expected_revision':w.revision,'body_hash':saved['body_hash'],
          'attempt_id':attempt.id,'confirm':'yes','confirm_name_1':'yes',
          'quoted_name_1':saved['patch']['changes'][1]['quote'][:2]}
    for i,c in enumerate(saved['patch']['changes']):
        data.update({f'{k}_{i}':str(v) if v is not None else '' for k,v in c.items()})
        data[f'active_{i}']='true'
    response=client.post(path,data=data,follow_redirects=False)
    assert response.status_code==303
    session.expire_all()
    current=session.scalar(select(WorkflowArtifact).join(WorkflowStep,WorkflowStep.active_artifact_id==WorkflowArtifact.id)
        .where(WorkflowArtifact.workflow_id==w.id,WorkflowArtifact.kind=='chapter_summary_delta',WorkflowArtifact.ordinal==2))
    assert len(current.payload['state_delta']['changes'])==2
    assert not session.query(StoryMemoryEntry).count()


@pytest.mark.parametrize('automatic',[False,True])
def test_recovery_cannot_erase_existing_plot_conflict(session,two_ready,session_factory,clock,automatic):
    from ainovel.services.creation_first import open_blockers
    from ainovel.services.chapter_retry import authorize_chapter_retry
    w=two_ready;service,attempt=saved_patch(session,w,session_factory,clock)
    review=session.scalar(select(WorkflowArtifact).join(WorkflowStep,WorkflowStep.id==WorkflowArtifact.step_id)
        .where(WorkflowArtifact.workflow_id==w.id,WorkflowArtifact.kind=='chapter_coverage',WorkflowArtifact.ordinal==2))
    review.payload={**review.payload,'conflicts':[dict(level=4,message='核心人物生死冲突',
        depends_on_next=True,possible_intentional=True,subjects=[])]}
    session.commit()
    if automatic:
        authorize_chapter_retry(session,w.id,w.revision,'author',clock=clock,continue_generation=True)
        make_orchestrator(session_factory,FakeProvider([]),clock).advance(w.id)
    else:service.recover_creation_first(w.id,2,w.revision,attempt.id)
    session.expire_all()
    assert open_blockers(session,w.id)
    assert not WorkflowService(session,clock=clock).can_resume(w.id)
    current=session.scalar(select(WorkflowArtifact).join(WorkflowStep,WorkflowStep.active_artifact_id==WorkflowArtifact.id)
        .where(WorkflowArtifact.workflow_id==w.id,WorkflowArtifact.kind=='chapter_summary_delta',WorkflowArtifact.ordinal==2))
    assert current.payload['state_delta']['changes']==[]
