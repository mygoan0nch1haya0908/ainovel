from copy import deepcopy
from hashlib import sha256
import pytest
from sqlalchemy import select
from test_orchestrator import ready_project, session_factory, clock
from test_partial_approval_service import two_ready
from ainovel.models import WorkflowArtifact, CharacterObservationRecord


def summary_with_people(session,w):
    body=session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.workflow_id==w.id,
        WorkflowArtifact.kind=='chapter_draft',WorkflowArtifact.ordinal==1))
    summary=session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.workflow_id==w.id,
        WorkflowArtifact.kind=='chapter_summary_delta',WorkflowArtifact.ordinal==1))
    quote=body.payload['body'][:2]
    value={'observation_key':'person-1','name':quote,'identity':'','entity_id':None,
        'evidence':[{'source_type':'chapter_draft','source_id':body.id,'source_version':body.content_hash,
            'content_hash':body.content_hash,'field_path':'/body','start':0,'end':2,'quote':quote}]}
    summary.payload={**summary.payload,'character_observations':[value]}
    session.commit()
    return summary,body


def test_register_is_idempotent_and_candidate_is_workflow_scoped(session,two_ready):
    from ainovel.services.character_memory import CharacterMemoryService
    summary,body=summary_with_people(session,two_ready)
    service=CharacterMemoryService(session)
    first=service.register(summary.id);session.commit()
    assert len(first)==1 and first[0].entity_id is None
    assert service.register(summary.id)[0].id==first[0].id
    assert len(service.candidates(two_ready.id,2))==1
    assert service.candidates(two_ready.id,1)==[]
    assert service.candidates('other-workflow',2)==[]
    service.invalidate([body.id],'author');session.commit()
    assert service.candidates(two_ready.id,2)==[]
    assert session.query(CharacterObservationRecord).count()==1


@pytest.mark.parametrize('case',['quote','hash','identity','source','entity'])
def test_unproven_character_observations_are_not_registered(session,two_ready,case):
    from ainovel.services.character_memory import CharacterMemoryService
    summary,body=summary_with_people(session,two_ready)
    payload=deepcopy(summary.payload);person=payload['character_observations'][0]
    if case=='quote':person['evidence'][0]['quote']='假名'
    if case=='hash':person['evidence'][0]['content_hash']='b'*64
    if case=='identity':person['identity']='原文未出现的神秘皇帝'
    if case=='source':person['evidence'][0]['source_id']='other'
    if case=='entity':person['entity_id']='unknown-entity'
    summary.payload=payload;session.commit()
    with pytest.raises(ValueError):CharacterMemoryService(session).register(summary.id)
    session.rollback();assert session.query(CharacterObservationRecord).count()==0


def test_legacy_summary_does_not_invent_people(session,two_ready):
    from ainovel.services.character_memory import CharacterMemoryService
    summary=session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.workflow_id==two_ready.id,
        WorkflowArtifact.kind=='chapter_summary_delta',WorkflowArtifact.ordinal==1))
    assert CharacterMemoryService(session).register(summary.id)==[]


def test_other_person_identity_in_same_quote_is_rejected(session,two_ready):
    from ainovel.services.character_memory import CharacterMemoryService
    summary,body=summary_with_people(session,two_ready)
    body.payload={**body.payload,'body':'张三站在门口。李四是医生。'+body.payload['body']}
    body.content_hash=sha256(body.payload['body'].encode()).hexdigest()
    text='张三站在门口。李四是医生。'
    person=deepcopy(summary.payload['character_observations'][0]);person.update(name='张三',identity='医生')
    person['evidence'][0].update(source_version=body.content_hash,content_hash=body.content_hash,end=len(text),quote=text)
    summary.payload={**summary.payload,'character_observations':[person]};session.commit()
    with pytest.raises(ValueError):CharacterMemoryService(session).register(summary.id)


def test_rejected_segment_excludes_people(session,two_ready):
    from ainovel.services.character_memory import CharacterMemoryService
    from ainovel.services.partial_approval import PartialApprovalService
    summary,body=summary_with_people(session,two_ready);s=CharacterMemoryService(session)
    row=s.register(summary.id)[0];session.commit()
    p=PartialApprovalService(session);segment=p.prepare(two_ready.id,1,two_ready.revision,'author')
    p.reject(segment.id,segment.revision,'人物身份错误','author')
    assert s.candidates(two_ready.id,2)==[]
    assert row.status=='INVALIDATED'


def test_cancel_invalidates_unapproved_people(session,two_ready):
    from ainovel.services.character_memory import CharacterMemoryService
    from ainovel.services.workflows import WorkflowService
    summary,body=summary_with_people(session,two_ready)
    service=CharacterMemoryService(session)
    row=service.register(summary.id)[0];session.commit()
    WorkflowService(session).cancel(two_ready.id,'author')
    session.expire_all()
    assert row.status=='INVALIDATED'
    assert service.candidates(two_ready.id,2)==[]


def test_writer_receives_only_prior_unapproved_people(session,two_ready):
    from ainovel.services.character_memory import CharacterMemoryService
    from ainovel.workflows.orchestrator import WorkflowOrchestrator
    from ainovel.models import WorkflowStep
    summary,body=summary_with_people(session,two_ready)
    service=CharacterMemoryService(session)
    row=service.register(summary.id)[0];session.commit()
    step=session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id==two_ready.id,
        WorkflowStep.kind=='WRITING',WorkflowStep.ordinal==2))
    payload=WorkflowOrchestrator._task_payload(session,two_ready,step,readonly=True)
    assert payload['candidate_characters'][0]['id']==row.id
    assert payload['candidate_characters'][0]['approved'] is False


@pytest.mark.parametrize('valid_evidence',[True,False])
def test_versioned_summary_registers_people_in_one_existing_call(session,two_ready,session_factory,clock,valid_evidence):
    from ainovel.services.character_memory import CharacterMemoryService
    from ainovel.services.partial_approval import PartialApprovalService
    from ainovel.providers.fake import FakeProvider
    from test_orchestrator import make_orchestrator,response
    from ainovel.models import WorkflowPromptSnapshot
    w=two_ready
    old=session.scalar(select(WorkflowPromptSnapshot).where(WorkflowPromptSnapshot.workflow_id==w.id,
        WorkflowPromptSnapshot.role=='chapter_summarizer'))
    old_schema=deepcopy(old.output_schema)
    CharacterMemoryService(session).enable(w.id,w.revision,'author')
    session.expire_all()
    body=session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.workflow_id==w.id,
        WorkflowArtifact.kind=='chapter_draft',WorkflowArtifact.ordinal==2))
    quote=body.payload['body'][:2]
    payload={'summary':'第二章摘要','state_delta':{},'character_observations':[
        {'observation_key':'person-2','name':quote,'identity':'','entity_id':None,'evidence':[
            {'source_type':'chapter_draft','source_id':body.id,'source_version':body.content_hash,
             'content_hash':body.content_hash,'field_path':'/body','start':0,'end':2,'quote':quote}]}]}
    if not valid_evidence:
        payload['character_observations'][0]['evidence'][0]['source_id']='forged-source'
    provider=FakeProvider([response(payload,99)])
    PartialApprovalService(session).retry_summary(w.id,2,w.revision,'author')
    make_orchestrator(session_factory,provider,clock).advance(w.id)
    session.expire_all()
    assert len(provider.requests)==1
    assert 'character_observations' in provider.requests[0].output_schema['properties']
    assert provider.requests[0].input_payload['body_source']['source_id']==body.id
    assert old.output_schema==old_schema
    assert session.query(CharacterObservationRecord).count()==int(valid_evidence)
    if valid_evidence:
        assert PartialApprovalService(session).eligibility(w.id).approvable_through==2
    else:
        from ainovel.models import ModelAttempt, WorkflowStep
        attempts=session.scalars(select(ModelAttempt).join(WorkflowStep,ModelAttempt.step_id==WorkflowStep.id)
            .where(WorkflowStep.workflow_id==w.id)).all()
        assert not any(a.status=='RUNNING' for a in attempts)
        assert any(a.status=='FAILED' and a.input_tokens==100 and a.output_tokens==50
            and 'character_evidence_mismatch' in (a.error_detail or '') for a in attempts)
        assert PartialApprovalService(session).eligibility(w.id).approvable_through==1
