"""Explicit, paged access to retained workflow history, separate from reading."""
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ainovel.db import get_session
from ainovel.models import WorkflowArtifact, WorkflowStep
from ainovel.web.routes import templates
from ainovel.web.workflow_routes import _workflow_row
from ainovel.web.reading_errors import reading_not_found

router = APIRouter()
PAGE_SIZE = 50


@router.get('/workflows/{workflow_id}/artifacts')
def history(workflow_id: str, request: Request, page: int = Query(1, ge=1, le=100000),
            session: Session = Depends(get_session)):
    try:
        workflow = _workflow_row(session, workflow_id)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        return reading_not_found(request, '工作流或所属项目不存在，请从“我的项目”重新进入。')
    scope = WorkflowArtifact.workflow_id == workflow_id
    total = session.scalar(select(func.count(WorkflowArtifact.id)).where(scope))
    if page > max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE):
        return reading_not_found(request, '这个历史记录页暂无内容，请返回记录首页。', workflow=workflow)
    rows = session.execute(select(WorkflowArtifact.id, WorkflowArtifact.kind,
        WorkflowArtifact.ordinal, WorkflowArtifact.visible_char_count,
        WorkflowArtifact.content_hash, WorkflowArtifact.created_at,
    ).where(scope).order_by(WorkflowArtifact.created_at.desc(), WorkflowArtifact.id.desc())
        .offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE)).mappings().all()
    return templates.TemplateResponse(request=request, name='artifact_history.html', context={
        'workflow': workflow, 'rows': rows, 'page': page, 'total': total,
        'has_next': page * PAGE_SIZE < total,
    })


@router.get('/workflows/{workflow_id}/artifacts/{artifact_id}')
def detail(workflow_id: str, artifact_id: str, request: Request,
           session: Session = Depends(get_session)):
    try:
        workflow = _workflow_row(session, workflow_id)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        return reading_not_found(request, '工作流或所属项目不存在，请从“我的项目”重新进入。')
    artifact = session.scalar(select(WorkflowArtifact).where(
        WorkflowArtifact.workflow_id == workflow_id, WorkflowArtifact.id == artifact_id))
    if artifact is None:
        return reading_not_found(request, '记录不存在或不属于当前工作流，请返回历史记录重新选择。', workflow=workflow)
    active = session.scalar(select(WorkflowStep.id).where(
        WorkflowStep.workflow_id == workflow_id, WorkflowStep.active_artifact_id == artifact_id))
    return templates.TemplateResponse(request=request, name='artifact_detail.html', context={
        'workflow': workflow, 'artifact': artifact, 'active': bool(active),
    })
