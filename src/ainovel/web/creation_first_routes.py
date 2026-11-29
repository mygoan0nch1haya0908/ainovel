"""Author decisions and reversible local edits; GET never invokes a model."""
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from ainovel.db import get_session
from ainovel.models import GenerationWorkflow, WorkflowArtifact
from ainovel.services import creation_first as service
from ainovel.services.workflows import WorkflowService
from ainovel.web.routes import templates
from ainovel.web.security import csrf_token, require_csrf

router=APIRouter()


def page(request,session,w,error=None):
    return templates.TemplateResponse(request=request,name='author_interventions.html',context={
        'workflow':w,'csrf_token':csrf_token(request),'items':service.interventions(session,w.id),
        'enabled':service.enabled(session,w.id),'blocking':service.open_blockers(session,w.id),
        'can_resume':WorkflowService(session).can_resume(w.id),'error':error,
        'adjustments':list(session.scalars(select(WorkflowArtifact).where(WorkflowArtifact.workflow_id==w.id,
            WorkflowArtifact.kind=='creation_adjustments').order_by(WorkflowArtifact.ordinal)))},
        status_code=409 if error else 200)


@router.get('/workflows/{workflow_id}/author-decisions')
def read(workflow_id:str,request:Request,session:Session=Depends(get_session)):
    w=session.get(GenerationWorkflow,workflow_id)
    if not w:raise HTTPException(404,'工作流不存在')
    return page(request,session,w)


@router.post('/workflows/{workflow_id}/creation-first')
def enable(workflow_id:str,request:Request,expected_revision:int=Form(...),
        session:Session=Depends(get_session),_csrf=Depends(require_csrf)):
    w=session.get(GenerationWorkflow,workflow_id)
    if not w:raise HTTPException(404,'工作流不存在')
    try:service.enable(session,w.id,expected_revision)
    except ValueError:return page(request,session,w,'暂未切换：请在任务暂停、没有未结束调用或待审批批次时重试。')
    return RedirectResponse(f'/workflows/{w.id}#workflow-next-step',303)


@router.post('/workflows/{workflow_id}/author-decisions/{artifact_id}/{index}')
def decide(workflow_id:str,artifact_id:str,index:int,request:Request,expected_revision:int=Form(...),
        action:str=Form(...),note:str=Form(...),session:Session=Depends(get_session),_csrf=Depends(require_csrf)):
    w=session.get(GenerationWorkflow,workflow_id)
    if not w:raise HTTPException(404,'工作流不存在')
    try:service.decide(session,w.id,expected_revision,artifact_id,index,action,note)
    except ValueError:return page(request,session,w,'未保存：请刷新版本，并填写作者决定。正在生成时，请等本次调用结束再处理。')
    return RedirectResponse(f'/workflows/{w.id}/author-decisions',303)


@router.post('/workflows/{workflow_id}/adjustments/{artifact_id}/undo')
def undo(workflow_id:str,artifact_id:str,request:Request,expected_revision:int=Form(...),
        session:Session=Depends(get_session),_csrf=Depends(require_csrf)):
    w=session.get(GenerationWorkflow,workflow_id)
    if not w:raise HTTPException(404,'工作流不存在')
    try:service.undo_adjustment(session,w.id,expected_revision,artifact_id)
    except ValueError:return page(request,session,w,'未撤销：正文或任务版本已变化。请先结束当前调用或分段审阅；已批准内容需通过正式修订处理。')
    return RedirectResponse(f'/workflows/{w.id}#workflow-next-step',303)
