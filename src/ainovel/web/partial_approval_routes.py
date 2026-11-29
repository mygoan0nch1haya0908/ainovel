"""Author-only checkpoints. Reading and preparing never dispatch a model."""
import json
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from ainovel.db import get_session
from ainovel.models import WorkflowApprovalSegment, GenerationWorkflow, WorkflowStep
from ainovel.agents.contracts import ChapterSummaryDelta
from ainovel.services.partial_approval import PartialApprovalService, active_segment
from ainovel.web.routes import templates
from ainovel.web.security import csrf_token, require_csrf

router=APIRouter()


def page(request,session,workflow_id,preview=None):
    from ainovel.services.memory_first import policy as memory_policy
    w=session.get(GenerationWorkflow,workflow_id)
    if w is None:
        raise HTTPException(404,'工作流不存在')
    service=PartialApprovalService(session);eligibility=service.eligibility(w.id)
    chapters=[]
    for ordinal in range(eligibility.approved_through+1,eligibility.readable_through+1):
        body=service._artifact(w.id,'chapter_draft',ordinal)
        summary=service._artifact(w.id,'chapter_summary_delta',ordinal)
        from ainovel.models import CharacterEntity
        from sqlalchemy import func
        choices=session.scalars(select(CharacterEntity).where(CharacterEntity.project_id==w.project_id,
            func.instr(body.text_content,CharacterEntity.name)>0).limit(50)).all() if memory_policy(session,w.id) else []
        from ainovel.services.memory_first import MemoryFirstService
        recovery=MemoryFirstService(session).recovery(w.id,ordinal) if not summary and memory_policy(session,w.id) else None
        report=MemoryFirstService(session).recovery_report(w.id,ordinal) if summary else None
        chapters.append({'ordinal':ordinal,'body':body,'summary':summary,'character_choices':choices,'memory_recovery':recovery,'recovery_report':report})
    history=list(session.scalars(select(WorkflowApprovalSegment).where(WorkflowApprovalSegment.workflow_id==w.id)
        .order_by(WorkflowApprovalSegment.created_at.desc())))
    from ainovel.services.output_capacity import capacity_status
    from ainovel.services.creation_first import enabled
    from ainovel.web.author_edit_routes import edit_context
    from ainovel.web.writing_actions import writing_actions
    segment = active_segment(session, w.id)
    step = session.scalar(select(WorkflowStep).where(
        WorkflowStep.workflow_id == w.id, WorkflowStep.position == w.current_position))
    recovery_ordinal = next((chapter['ordinal'] for chapter in chapters
        if step and step.kind == 'SUMMARIZING' and step.ordinal == chapter['ordinal']
        and chapter['memory_recovery']), None)
    return templates.TemplateResponse(request=request,name='partial_approval.html',context={
        **edit_context(session,w),
        **writing_actions(session, w, step, segment, capacity=capacity_status(session,w),
                          memory_recovery=recovery_ordinal is not None),
        'memory_recovery_ordinal': recovery_ordinal,
        'workflow':w,'eligibility':eligibility,'chapters':chapters,'segment':segment,
        'creation_first_enabled':enabled(session,w.id),
        'history':history,'preview':preview,'csrf_token':csrf_token(request),'memory_first_settings':memory_policy(session,w.id)})


def back(workflow_id):
    return RedirectResponse(f'/workflows/{workflow_id}/partial-review',status_code=303)


def invalid():
    return HTTPException(422,'操作未执行：状态、版本、检查结果或剩余预算已变化；请返回刷新。摘要须为非空文本，状态变化须为 JSON 对象。')


@router.get('/workflows/{workflow_id}/partial-review')
def read(workflow_id:str,request:Request,session:Session=Depends(get_session)):
    return page(request,session,workflow_id)


@router.post('/workflows/{workflow_id}/partial-review/prepare')
def prepare(workflow_id:str,expected_revision:int=Form(...),end_ordinal:int=Form(...),
            session:Session=Depends(get_session),_csrf:None=Depends(require_csrf)):
    try:
        PartialApprovalService(session).prepare(workflow_id,end_ordinal,expected_revision,'author')
    except (ValueError,PermissionError):
        raise invalid() from None
    return back(workflow_id)


@router.post('/workflows/{workflow_id}/partial-review/summaries/{ordinal}')
def summary(workflow_id:str,ordinal:int,request:Request,expected_revision:int=Form(...),body_hash:str=Form(...),
            summary:str=Form(...),state_delta:str=Form(...),confirm_no_changes:str=Form(''),confirm:str=Form(''),
            session:Session=Depends(get_session),_csrf:None=Depends(require_csrf)):
    try:
        value=json.loads(state_delta)
        if not isinstance(value,dict) or (not value and confirm_no_changes!='yes'):
            raise ValueError('explicit object required')
        ChapterSummaryDelta.model_validate({'summary':summary,'state_delta':value})
        if confirm!='yes':
            return page(request,session,workflow_id,{'ordinal':ordinal,'expected_revision':expected_revision,
                'body_hash':body_hash,'summary':summary,'state_delta':state_delta,'confirm_no_changes':confirm_no_changes})
        PartialApprovalService(session).confirm_summary(workflow_id,ordinal,expected_revision,body_hash,summary,value,'author',
                                                       confirm_no_changes=confirm_no_changes=='yes')
    except (ValueError,PermissionError):
        raise invalid() from None
    return back(workflow_id)


@router.post('/approval-segments/{segment_id}/{action}')
def decision(segment_id:str,action:str,request:Request,expected_revision:int=Form(...),workflow_revision:int=Form(0),
             reason:str=Form(''),provider_consent:str=Form(''),session:Session=Depends(get_session),
             _csrf:None=Depends(require_csrf)):
    if action not in {'review','approve','reject','cancel','revise'}:
        raise HTTPException(404,'操作不存在')
    if action=='review' and provider_consent!='yes':
        raise HTTPException(422,'请核对用量并明确授权本次范围检查；可能产生费用。')
    service=PartialApprovalService(session)
    segment=session.get(WorkflowApprovalSegment,segment_id)
    if segment is None:
        raise HTTPException(404,'审阅分段不存在')
    workflow_id=segment.workflow_id
    try:
        if action=='review':
            service.start_review(segment_id,expected_revision,'author')
            session.rollback()
            request.app.state.orchestrator_factory().run_until_blocked(workflow_id)
        elif action=='approve':service.approve(segment_id,expected_revision,'author')
        elif action=='reject':service.reject(segment_id,expected_revision,reason,'author')
        elif action=='cancel':service.cancel(segment_id,expected_revision,'author')
        else:service.revise(segment_id,expected_revision,workflow_revision,'author')
    except (ValueError,PermissionError):
        session.rollback()
        raise invalid() from None
    return back(workflow_id)


@router.post('/workflows/{workflow_id}/partial-review/summaries/{ordinal}/retry')
def retry_summary(workflow_id:str,ordinal:int,request:Request,expected_revision:int=Form(...),provider_consent:str=Form(''),
                  session:Session=Depends(get_session),_csrf:None=Depends(require_csrf)):
    if provider_consent!='yes':
        raise HTTPException(422,'请确认用量并授权只重试本章摘要一次。')
    try:
        PartialApprovalService(session).retry_summary(workflow_id,ordinal,expected_revision,'author')
        session.rollback()
        request.app.state.orchestrator_factory().advance(workflow_id)
    except (ValueError,PermissionError):
        session.rollback()
        raise invalid() from None
    return back(workflow_id)


@router.post('/workflows/{workflow_id}/resume-remaining')
def resume(workflow_id:str,expected_revision:int=Form(...),session:Session=Depends(get_session),
           _csrf:None=Depends(require_csrf)):
    try:PartialApprovalService(session).resume_remaining(workflow_id,expected_revision,'author')
    except (ValueError,PermissionError):raise invalid() from None
    return RedirectResponse(f'/workflows/{workflow_id}',status_code=303)
