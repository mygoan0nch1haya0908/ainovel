from copy import deepcopy
from hashlib import sha256
import pytest
from sqlalchemy import select
from test_orchestrator import ready_project,session_factory,clock,response,make_orchestrator
from test_partial_approval_service import two_ready
from ainovel.models import WorkflowArtifact,WorkflowStep,CorrectionCycle
from ainovel.providers.fake import FakeProvider
from ainovel.services.partial_approval import PartialApprovalService,fingerprint
from ainovel.agents.correction_contracts import CorrectionProposal


@pytest.fixture
def failed_review(session,two_ready,session_factory,clock):
    w=two_ready;s=PartialApprovalService(session)
    body=s._artifact(w.id,'chapter_draft',1)
    body.payload={**body.payload,'body':'雇主：新名。\n'+body.payload['body']}
    body.text_content=body.payload['body'];body.content_hash=sha256(body.text_content.encode()).hexdigest()
    summary=s._artifact(w.id,'chapter_summary_delta',1)
    summary.payload={'summary':'摘要','state_delta':{'雇主':'旧名'}}
    summary.text_content='摘要';summary.content_hash=sha256('摘要'.encode()).hexdigest()
    plan=s._plan(w.id);value=deepcopy(plan.payload)
    value['chapters'][0]['goal']='雇主：新名。'
    plan.payload=value
    session.commit()
    from ainovel.services.context import ContextIndexService
    ContextIndexService(session).index_workflow_artifact(summary.id)
    seg=s.prepare(w.id,1,w.revision,'author');s.start_review(seg.id,seg.revision,'author')
    # This legacy/model-fallback fixture names a bad value but leaves its role unclear.
    # Clear role + exact dual labels is covered by the local-correction tests.
    p=FakeProvider([response({'passed':False,'issues':['姓名记录“旧名”有误，需要核对对应身份'],'evidence_queries':[]},90)])
    make_orchestrator(session_factory,p,clock).advance(w.id)
    session.expire_all()
    assert w.status=='PAUSED_REVIEW'
    return w,seg,body,summary,plan


def proposal_for(body,summary,plan):
    text='雇主：新名。'
    refs=[]
    for kind,source,path in [('chapter_draft',body,'/body'),('approved_plan',plan,'/chapters/0/goal')]:
        refs.append(dict(source_type=kind,source_id=source.id,source_version=source.content_hash,
            content_hash=source.content_hash,field_path=path,start=0,end=len(text),quote=text))
    return CorrectionProposal.model_validate(dict(corrections=[dict(summary_id=summary.id,
        summary_hash=fingerprint(summary.payload),path='/state_delta/雇主',old_value='旧名',new_value='新名',
        entity_id=None,role='雇主',evidence=refs)],unresolved_reasons=[]))


def test_authorization_is_idempotent_and_binds_sources(session,failed_review):
    from ainovel.services.automatic_correction import AutomaticCorrectionService
    w,seg,body,summary,plan=failed_review
    service=AutomaticCorrectionService(session)
    cycle=service.authorize(w.id,w.revision,'author')
    assert service.authorize(w.id,w.revision,'author').id==cycle.id
    assert session.query(CorrectionCycle).count()==1
    assert service.validate(cycle.id,proposal_for(body,summary,plan))==[]


@pytest.mark.parametrize('case',['forged','stale_body','wrong_old','unbound_role','approved_plan_changed'])
def test_unsafe_correction_is_rejected(session,failed_review,case):
    from ainovel.services.automatic_correction import AutomaticCorrectionService
    w,seg,body,summary,plan=failed_review;s=AutomaticCorrectionService(session)
    cycle=s.authorize(w.id,w.revision,'author');p=proposal_for(body,summary,plan)
    if case=='forged':p.corrections[0].evidence[0].source_id='forged'
    if case=='stale_body':body.payload={**body.payload,'body':body.payload['body']+'变更'};session.commit()
    if case=='wrong_old':p.corrections[0].old_value='其他'
    if case=='unbound_role':p.corrections[0].role='陌生人'
    if case=='approved_plan_changed':plan.payload={**plan.payload,'changed':True};session.commit()
    assert s.validate(cycle.id,p)


@pytest.mark.parametrize('field',['goal','ending_hook'])
def test_conflict_outside_selected_quote_is_rejected(session,failed_review,field):
    from ainovel.services.automatic_correction import AutomaticCorrectionService
    w,seg,body,summary,plan=failed_review
    value=deepcopy(plan.payload);value['chapters'][0][field]+='雇主：另一名。'
    plan.payload=value;session.commit()
    s=AutomaticCorrectionService(session);cycle=s.authorize(w.id,w.revision,'author')
    assert s.validate(cycle.id,proposal_for(body,summary,plan))


def test_chapter_title_cannot_replace_body_evidence(session,failed_review):
    from ainovel.services.automatic_correction import AutomaticCorrectionService
    w,seg,body,summary,plan=failed_review
    body.payload={**body.payload,'title':'雇主：新名。'}
    seg.artifact_manifest={**seg.artifact_manifest,**PartialApprovalService(session)._manifest(w,1,1)}
    session.commit()
    s=AutomaticCorrectionService(session);cycle=s.authorize(w.id,w.revision,'author')
    p=proposal_for(body,summary,plan);p.corrections[0].evidence[0].field_path='/title'
    assert s.validate(cycle.id,p)


def test_apply_preserves_body_plan_and_old_summary(session,failed_review):
    from ainovel.services.automatic_correction import AutomaticCorrectionService
    w,seg,body,summary,plan=failed_review;s=AutomaticCorrectionService(session)
    cycle=s.authorize(w.id,w.revision,'author')
    before=(deepcopy(body.payload),deepcopy(plan.payload),deepcopy(summary.payload))
    ids=s.apply(cycle.id,proposal_for(body,summary,plan),cycle.revision)
    session.expire_all()
    assert (body.payload,plan.payload,summary.payload)==before
    assert len(ids)==1
    replacement=session.get(WorkflowArtifact,ids[0])
    assert replacement.payload['state_delta']['雇主']=='新名'
    assert session.get(WorkflowStep,summary.step_id).active_artifact_id==replacement.id
    assert seg.artifact_manifest['chapters'][0]['summary_id']==replacement.id
    later=session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,
        WorkflowStep.ordinal==2,WorkflowStep.kind=='VALIDATING_CHAPTER'))
    assert later.status=='PENDING' and later.active_artifact_id is None
    assert session.scalar(select(WorkflowArtifact.id).where(WorkflowArtifact.workflow_id==w.id,
        WorkflowArtifact.ordinal==2,WorkflowArtifact.kind=='chapter_draft'))
    with pytest.raises(ValueError):s.apply(cycle.id,proposal_for(body,summary,plan),cycle.revision)


def test_index_failure_rolls_back_entire_correction(session,failed_review,monkeypatch):
    from ainovel.services.automatic_correction import AutomaticCorrectionService
    from ainovel.services.context import ContextIndexService
    w,seg,body,summary,plan=failed_review;s=AutomaticCorrectionService(session)
    cycle=s.authorize(w.id,w.revision,'author')
    count=session.query(WorkflowArtifact).count();manifest=deepcopy(seg.artifact_manifest)
    def fail(*args,**kwargs):raise RuntimeError('index unavailable')
    monkeypatch.setattr(ContextIndexService,'index_workflow_artifact',fail)
    with pytest.raises(RuntimeError):s.apply(cycle.id,proposal_for(body,summary,plan),cycle.revision)
    session.expire_all()
    assert session.query(WorkflowArtifact).count()==count
    assert session.get(WorkflowStep,summary.step_id).active_artifact_id==summary.id
    assert seg.artifact_manifest==manifest and cycle.applied is False


def test_unchanged_people_rebound_with_audit_on_summary_replacement(session,failed_review):
    from test_character_candidates import summary_with_people
    from ainovel.services.character_memory import CharacterMemoryService
    from ainovel.services.automatic_correction import AutomaticCorrectionService
    from ainovel.models import AuditEvent
    w,seg,body,summary,plan=failed_review
    summary,body=summary_with_people(session,w)
    # Prepare fixture's frozen segment after its test-only source addition.
    seg.artifact_manifest={**seg.artifact_manifest,**PartialApprovalService(session)._manifest(w,1,1)};session.commit()
    people=CharacterMemoryService(session);row=people.register(summary.id)[0];session.commit()
    s=AutomaticCorrectionService(session);cycle=s.authorize(w.id,w.revision,'author')
    ids=s.apply(cycle.id,proposal_for(body,summary,plan),cycle.revision)
    assert row.summary_id==ids[0]
    assert people.candidates(w.id,2)
    assert session.scalar(select(AuditEvent.id).where(AuditEvent.entity_id==row.id,AuditEvent.action=='character_summary_rebound'))
