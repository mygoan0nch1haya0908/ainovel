"""Independent opinions and explicit two-step prose cleanup."""
import json
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from ainovel.db import get_session
from ainovel.models import NovelProject
from ainovel.services.review_notes import ReviewNotes
from ainovel.services.content_cleanup import ContentCleanup
from ainovel.web.routes import templates
from ainovel.web.security import csrf_token, require_csrf

router = APIRouter()


def page(request, session, project_id, *, preview=None, message=None, status=200):
    project = session.get(NovelProject, project_id)
    if not project:
        from fastapi import HTTPException
        raise HTTPException(404, '作品不存在')
    return templates.TemplateResponse(request=request, name='content_management.html', status_code=status,
        context=dict(project=project, notes=ReviewNotes(session).list(project_id), preview=preview,
                     message=message, csrf_token=csrf_token(request)))


@router.get('/projects/{project_id}/content-management')
def management(project_id: str, request: Request, session: Session=Depends(get_session)):
    return page(request, session, project_id)


@router.post('/projects/{project_id}/review-notes/{action}')
def notes_action(project_id: str, action: str, request: Request, body: str=Form(''),
        start: str=Form(''), end: str=Form(''), selected: list[str]=Form([]),
        confirmation: str=Form(''), expected: str=Form(''), session: Session=Depends(get_session),
        _csrf: None=Depends(require_csrf)):
    service = ReviewNotes(session)
    try:
        if action == 'save':
            service.add(project_id, body, int(start) if start else None, int(end) if end else None)
            message = '审阅意见已保存。后续新写作任务将按适用章节读取，不会自动重新生成正文。'
        elif action == 'import':
            service.import_legacy(project_id); message = '已导入旧审阅意见，重复导入不会创建重复记录。'
        elif action == 'delete-preview':
            chosen = {n.id:n for n in service.list(project_id) if n.id in selected}
            if not chosen or set(chosen) != set(selected): raise ValueError('请选择有效意见')
            return page(request, session, project_id, preview={'kind':'notes',
                'notes':list(chosen.values()), 'expected':json.dumps({i:n.revision for i,n in chosen.items()})})
        elif action == 'delete':
            if confirmation != '删除意见': raise ValueError('请输入“删除意见”确认，正文不会受影响')
            versions = json.loads(expected)
            if not isinstance(versions, dict) or any(type(v) is not int for v in versions.values()):
                raise ValueError('预览无效')
            service.delete(project_id, versions); message = '所选审阅意见已删除，正文未改变。'
        else: raise ValueError('未知操作')
        return page(request, session, project_id, message=message)
    except (ValueError, TypeError):
        session.rollback()
        return page(request, session, project_id, message='操作未完成：请核对内容、章节范围或预览版本后重试。', status=409)


@router.post('/projects/{project_id}/content-cleanup/{action}')
def cleanup_action(project_id: str, action: str, request: Request, scope: str=Form(''),
        fingerprint: str=Form(''), confirmation: str=Form(''), session: Session=Depends(get_session),
        _csrf: None=Depends(require_csrf)):
    try:
        service = ContentCleanup(session)
        if action == 'preview':
            # Explicit import is local, does not modify prose or make LLM calls.
            ReviewNotes(session).import_legacy(project_id)
            return page(request, session, project_id, preview={'kind':'prose', **service.preview(project_id, scope)})
        if action != 'execute': raise ValueError('未知操作')
        service.execute(project_id, scope, fingerprint, confirmation)
        return page(request, session, project_id, message='所选正文已清理，审阅意见、设定与大纲已保留。请返回项目按原设定开始新工作流。')
    except ValueError as error:
        session.rollback()
        return page(request, session, project_id, message=str(error), status=409)
