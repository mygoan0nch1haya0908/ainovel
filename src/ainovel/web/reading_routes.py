"""Read-only approved manuscript library; no model or approval side effects."""
from fastapi import APIRouter, Depends, Path, Query, Request
from sqlalchemy.orm import Session

from ainovel.db import get_session
from ainovel.models import NovelProject
from ainovel.services.reading import ApprovedReadingService
from ainovel.web.routes import templates
from ainovel.web.reading_errors import reading_not_found

router = APIRouter()


@router.get('/projects/{project_id}/reading')
def catalog(project_id: str, request: Request, page: int = Query(1, ge=1, le=100000),
            q: str = Query('',max_length=100),
            session: Session = Depends(get_session)):
    project = session.get(NovelProject, project_id)
    if project is None:
        return reading_not_found(request, '项目不存在，请从“我的项目”重新进入。')
    try:
        context = ApprovedReadingService(session).catalog(project_id, page)
    except LookupError:
        return reading_not_found(request, '这个目录页暂无内容，请返回正文目录首页。', project=project)
    from ainovel.services.memory_first import MemoryFirstService
    matches=MemoryFirstService(session).search_passages(project_id,q) if len(q.strip())>=2 else []
    return templates.TemplateResponse(request=request, name='reading_index.html',
        context={'project': project, 'query':q,'matches':matches, **context})


@router.get('/projects/{project_id}/reading/{number}')
def chapter(project_id: str, request: Request, number: int = Path(..., ge=1),
            session: Session = Depends(get_session)):
    project = session.get(NovelProject, project_id)
    if project is None:
        return reading_not_found(request, '项目不存在，请从“我的项目”重新进入。')
    try:
        context = ApprovedReadingService(session).chapter(project_id, number)
    except LookupError:
        return reading_not_found(request, '本章不存在或尚无作者批准的正文。未批准的稿件请在创作工作流中审阅。', project=project)
    return templates.TemplateResponse(request=request, name='reading_chapter.html',
        context={'project': project, **context})
