from datetime import timedelta
from uuid import uuid4

from sqlalchemy import select
from test_chapter_retry import exhausted
from test_orchestrator import ready_project, session_factory, clock
from test_workflow_web import csrf
from ainovel.models import ModelAttempt, WorkflowStep, WorkflowArtifact, AuditEvent


def history(session, ready_project, session_factory, clock):
    w = exhausted(session, ready_project, session_factory, clock)
    step = session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id == w.id, WorkflowStep.kind == 'WRITING', WorkflowStep.ordinal == 1))
    # Anchor synthetic attempts after the persisted attempts, not the fixture clock:
    # model timestamps use the database clock whereas workflow leases use FrozenClock.
    latest = max(session.scalars(select(ModelAttempt.created_at).join(WorkflowStep).where(WorkflowStep.workflow_id == w.id)))
    for i in range(3, 7):
        session.add(ModelAttempt(id=str(uuid4()), step_id=step.id, attempt_number=i, status='FAILED',
            request_digest='a'*64, error_code='provider_timeout', error_detail=f'failure-detail-{i}',
            input_tokens=None, output_tokens=None, created_at=latest+timedelta(seconds=i)))
    session.commit()
    return w


def test_recent_three_and_lazy_history(client, session, ready_project, session_factory, clock):
    w = history(session, ready_project, session_factory, clock)
    page = client.get(f'/workflows/{w.id}')
    assert 'failure-detail-6' in page.text and 'failure-detail-4' in page.text
    assert 'failure-detail-3' not in page.text
    older = client.get(f'/workflows/{w.id}/failures?page=1')
    assert older.status_code == 200
    assert 'failure-detail-3' in older.text and 'failure-detail-6' not in older.text


def test_clear_only_failure_details_and_preserve_usage_plan_cooldown(client, session, ready_project, session_factory, clock):
    w = history(session, ready_project, session_factory, clock)
    path = f'/workflows/{w.id}'
    a = session.scalar(select(ModelAttempt).join(WorkflowStep).where(WorkflowStep.workflow_id == w.id, ModelAttempt.error_detail == 'failure-detail-6'))
    event = AuditEvent(id=str(uuid4()), project_id=w.project_id, entity_id=w.id, entity_type='generation_workflow',
        action='llm_call_failed', actor='system', details={'attempt_id':a.id,'diagnostic':{'message':'sensitive-detail'},'cooldown_seconds':60,'retry_not_before':9999999999})
    session.add(event); session.commit()
    plan = session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.workflow_id == w.id))
    baseline = (plan.content_hash, plan.payload, w.model_calls_used, w.actual_output_tokens)
    url = path+f'/failures/{a.id}/delete'
    assert client.post(url, data={'confirm':'yes'}).status_code == 403
    token = csrf(client,path)
    assert client.post(url,data={'csrf_token':token}).status_code == 422
    assert client.post(url,data={'csrf_token':token,'confirm':'yes'},follow_redirects=False).status_code == 303
    session.expire_all()
    assert a.status == 'FAILED' and a.error_detail is None and a.input_tokens is None
    assert (plan.content_hash,plan.payload,w.model_calls_used,w.actual_output_tokens) == baseline
    assert event.details['retry_not_before'] == 9999999999 and 'diagnostic' not in event.details
    assert 'failure-detail-6' not in client.get(path).text
    success = session.scalar(select(ModelAttempt).join(WorkflowStep).where(WorkflowStep.workflow_id == w.id,ModelAttempt.status == 'SUCCEEDED'))
    if success is None:
        success = session.scalar(select(ModelAttempt).join(WorkflowStep).where(WorkflowStep.workflow_id == w.id,ModelAttempt.status != 'FAILED'))
    assert client.post(path+f'/failures/{success.id}/delete',data={'csrf_token':token,'confirm':'yes'}).status_code == 422


def test_clear_older_keeps_latest_three(client, session, ready_project, session_factory, clock):
    w=history(session,ready_project,session_factory,clock)
    path=f'/workflows/{w.id}'
    token=csrf(client,path)
    assert client.post(path+'/failures/clear-older',data={'csrf_token':token,'confirm':'yes'},follow_redirects=False).status_code==303
    page=client.get(path)
    assert all(f'failure-detail-{i}' in page.text for i in (4,5,6))
    assert 'failure-detail-3' not in client.get(path+'/failures?page=1').text


def test_running_and_wrong_workflow_are_protected(client, session, ready_project, session_factory, clock):
    w=history(session,ready_project,session_factory,clock)
    path=f'/workflows/{w.id}'
    token=csrf(client,path)
    row=session.scalar(select(ModelAttempt).where(ModelAttempt.error_detail=='failure-detail-6'))
    step=session.get(WorkflowStep,row.step_id)
    step.status='RUNNING'
    session.commit()
    data={'csrf_token':token,'confirm':'yes'}
    assert client.post(path+f'/failures/{row.id}/delete',data=data).status_code==422
    assert client.post(path+'/failures/clear-older',data=data).status_code==422
    assert client.post(f'/workflows/{uuid4()}/failures/{row.id}/delete',data=data).status_code==404
    session.expire_all()
    assert row.error_detail=='failure-detail-6'
