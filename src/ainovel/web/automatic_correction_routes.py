"""Explicit author authorization for bounded corrections and character classification."""
from fastapi import APIRouter,Depends,Form,HTTPException,Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from ainovel.db import get_session
from ainovel.models import GenerationWorkflow,CorrectionCycle,CharacterObservationRecord,CharacterEntity,WorkflowStep,ModelAttempt
from ainovel.services.automatic_correction import AutomaticCorrectionService
from ainovel.services.character_memory import CharacterMemoryService,character_snapshot
from ainovel.web.routes import templates
from ainovel.web.security import csrf_token,require_csrf

router=APIRouter()


def back(workflow_id):
    return RedirectResponse(f'/workflows/{workflow_id}/automatic-correction',status_code=303)


@router.get('/workflows/{workflow_id}/automatic-correction')
def read(workflow_id:str,request:Request,session:Session=Depends(get_session)):
    w=session.get(GenerationWorkflow,workflow_id)
    if not w:raise HTTPException(404,'工作流不存在')
    from ainovel.services.author_edits import open_edit, unfinished_recheck
    author_edit_pending=open_edit(session,w.id) or unfinished_recheck(session,w.id)
    cycles=list(session.scalars(select(CorrectionCycle).where(CorrectionCycle.workflow_id==w.id).order_by(CorrectionCycle.created_at.desc())))
    current=session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,WorkflowStep.position==w.current_position))
    from ainovel.services.memory_first import MemoryFirstService
    recovery=MemoryFirstService(session).recovery(w.id,current.ordinal) if current and current.kind=='SUMMARIZING' else None
    from ainovel.services.writing_maintenance import maintenance_enabled
    from ainovel.models import CharacterBackfillJob, WorkflowArtifact, ModelProfileVersion, WorkflowApprovalSegment, WritingBatch
    profile=session.get(ModelProfileVersion,w.model_profile_version_id) if w.model_profile_version_id else None
    from ainovel.services.llm_diagnostics import diagnostic_rows
    from ainovel.services.partial_approval import active_segment
    attempts={c.id:session.get(ModelAttempt,c.recheck_attempt_id or c.proposal_attempt_id)
              if c.recheck_attempt_id or c.proposal_attempt_id else None for c in cycles}
    attempt_ids=[a.id for a in attempts.values() if a is not None]
    diagnostics={row['attempt_id']:row['diagnostic'] for row in diagnostic_rows(session,w.id,attempt_ids)}
    review_feedback=None
    if cycles and cycles[0].recheck_attempt_id:
        attempt=attempts[cycles[0].id]
        review_step=session.get(WorkflowStep,cycles[0].review_step_id)
        if attempt and attempt.status=='COMPLETED' and review_step and review_step.active_artifact_id:
            review_feedback=session.get(WorkflowArtifact,review_step.active_artifact_id)
    approval_href=None
    active_review = active_segment(session, w.id)
    if w.status=='AWAITING_CONTENT_APPROVAL' and w.candidate_batch_id:
        approval_href=(f'/workflows/{w.id}/partial-review' if active_review
                       else f'/batches/{w.candidate_batch_id}')
    latest_scope_approved=False
    if cycles:
        segment_id=cycles[0].bindings.get('segment_id')
        segment=session.get(WorkflowApprovalSegment,segment_id) if segment_id else None
        batch=session.get(WritingBatch,w.candidate_batch_id) if not segment_id and w.candidate_batch_id else None
        latest_scope_approved=bool(segment and segment.workflow_id==w.id and segment.status=='APPROVED'
            or batch and batch.source_workflow_id==w.id and batch.status=='approved')
    from ainovel.services.output_capacity import capacity_status
    from ainovel.web.writing_actions import writing_actions
    return templates.TemplateResponse(request=request,name='automatic_correction.html',context={
        **writing_actions(session, w, current, active_review, capacity=capacity_status(session,w),
                          memory_recovery=recovery),
        'author_edit_pending':author_edit_pending,
        'memory_recovery':recovery,'memory_recovery_ordinal':current.ordinal if recovery else None,
        'latest_cycle':cycles[0] if cycles else None,'review_feedback':review_feedback,
        'approval_href':approval_href,'llm_diagnostics':diagnostics,
        'latest_scope_approved':latest_scope_approved,
        'maintenance_enabled':maintenance_enabled(session,w.id),
        'model_endpoint':profile.base_url if profile else None,
        'backfill_jobs':list(session.scalars(select(CharacterBackfillJob).where(CharacterBackfillJob.workflow_id==w.id).order_by(CharacterBackfillJob.created_at.desc()))),
        'body_ordinals':list(session.scalars(select(WorkflowArtifact.ordinal).join(WorkflowStep,WorkflowStep.active_artifact_id==WorkflowArtifact.id).where(WorkflowArtifact.workflow_id==w.id,WorkflowArtifact.kind=='chapter_draft',WorkflowStep.status=='COMPLETED').order_by(WorkflowArtifact.ordinal))),
        'workflow':w,'csrf_token':csrf_token(request),'characters_enabled':character_snapshot(session,w.id) is not None,
        'cycles':cycles,'current_step_id':current.id if current else None,
        'attempts':attempts,
        'people':list(session.scalars(select(CharacterObservationRecord).where(CharacterObservationRecord.workflow_id==w.id).order_by(CharacterObservationRecord.ordinal))),
        'entities':list(session.scalars(select(CharacterEntity).where(CharacterEntity.project_id==w.project_id)))})


@router.post('/workflows/{workflow_id}/automatic-correction/enable')
def enable(workflow_id:str,request:Request,expected_revision:int=Form(...),provider_consent:str=Form(''),
           session:Session=Depends(get_session),_csrf:None=Depends(require_csrf)):
    if provider_consent!='yes':raise HTTPException(422,'请明确授权最多两次模型调用，可能产生费用。')
    try:
        service=AutomaticCorrectionService(session)
        cycle=service.authorize(workflow_id,expected_revision,'author')
        service.start(cycle.id,cycle.revision,'author')
        session.rollback()
        request.app.state.orchestrator_factory().run_until_blocked(workflow_id)
    except (ValueError,PermissionError):
        session.rollback()
        raise HTTPException(422,'未继续执行：状态或来源已变化、已使用本轮纠错，或需要作者处理。请刷新查看。') from None
    return back(workflow_id)


@router.post('/correction-cycles/{cycle_id}/retry')
@router.post('/correction-cycles/{cycle_id}/confirm')
def correction_action(cycle_id:str,request:Request,expected_revision:int=Form(...),provider_consent:str=Form(''),
                      identity_confirmed:str=Form(''),
                      session:Session=Depends(get_session),_csrf:None=Depends(require_csrf)):
    if provider_consent!='yes':raise HTTPException(422,'请确认旧请求停止并授权本次模型调用，可能收费。')
    cycle=session.get(CorrectionCycle,cycle_id)
    if not cycle:raise HTTPException(404,'修正记录不存在')
    workflow_id=cycle.workflow_id
    try:
        service=AutomaticCorrectionService(session)
        if request.url.path.endswith('/retry'):service.retry(cycle_id,expected_revision,'author')
        else:service.confirm(cycle_id,expected_revision,'author',identity_confirmed=identity_confirmed=='yes')
        session.rollback()
        request.app.state.orchestrator_factory().run_until_blocked(workflow_id)
    except (ValueError,PermissionError):
        session.rollback()
        raise HTTPException(422,'未继续：请确认身份依据，刷新检查来源版本、未完成调用和剩余预算。请返回纠错页核对差异；未清空历史计数。') from None
    return back(workflow_id)


@router.post('/workflows/{workflow_id}/character-memory/enable')
def enable_people(workflow_id:str,expected_revision:int=Form(...),session:Session=Depends(get_session),_csrf:None=Depends(require_csrf)):
    try:CharacterMemoryService(session).enable(workflow_id,expected_revision,'author')
    except ValueError:raise HTTPException(422,'当前状态不能升级摘要协议，请暂停任务并刷新页面。') from None
    return back(workflow_id)


@router.post('/correction-cycles/{cycle_id}/recover')
def recover(cycle_id:str,request:Request,expected_revision:int=Form(...),provider_consent:str=Form(''),
            session:Session=Depends(get_session),_csrf:None=Depends(require_csrf)):
    if provider_consent!='yes':raise HTTPException(422,'恢复不会重发提案，但剩余的一次复检可能调用模型，请明确授权。')
    cycle=session.get(CorrectionCycle,cycle_id)
    if not cycle:raise HTTPException(404,'修正记录不存在')
    workflow_id=cycle.workflow_id
    try:
        AutomaticCorrectionService(session).recover(cycle_id,expected_revision,'author')
        session.rollback();request.app.state.orchestrator_factory().run_until_blocked(workflow_id)
    except ValueError:
        session.rollback();raise HTTPException(422,'没有可恢复的已保存结果，或任务仍在运行；未重发请求。') from None
    return back(workflow_id)


@router.post('/character-observations/{observation_id}/resolve')
def resolve(observation_id:str,expected_revision:int=Form(...),action:str=Form(...),entity_id:str=Form(''),
            session:Session=Depends(get_session),_csrf:None=Depends(require_csrf)):
    try:row=CharacterMemoryService(session).resolve(observation_id,expected_revision,action,entity_id or None,'author')
    except ValueError:raise HTTPException(422,'人物来源、状态或版本已变化，或所选实体不属于当前项目。') from None
    return back(row.workflow_id)
