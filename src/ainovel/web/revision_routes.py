from uuid import uuid4
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from ainovel.db import get_session
from ainovel.models import GenerationWorkflow, WritingBatch, NovelProject
from ainovel.agents.revision_contracts import RevisionDraftInput
from ainovel.services.author_revisions import AuthorRevisionService
from ainovel.services.revision_diff import revision_diff
from ainovel.web.routes import templates
from ainovel.web.security import csrf_token, require_csrf
from ainovel.web.profile_selection import bound_profile

router = APIRouter()


def page(request, session, *, row=None, source=None, data=None, error=None, status=200, diff=False, submitted=None):
    if row:
        source = row.source_snapshot
        data = dict(kind=row.kind, source_workflow_id=row.source_workflow_id,
            source_batch_id=row.source_batch_id, feedback=row.feedback,
            chapter_ordinals=row.chapter_ordinals, changes_plan=row.changes_plan)
        if submitted and row.status == 'DRAFT':
            data.update(submitted)
    workflow = session.get(GenerationWorkflow, data['source_workflow_id'])
    child = session.get(GenerationWorkflow, row.child_workflow_id) if row and row.child_workflow_id else None
    service = AuthorRevisionService(session)
    return templates.TemplateResponse(request=request, name='revision_diff.html' if diff else 'revision.html', context=dict(
        request=request, row=row, source=source, data=data, workflow=workflow, child=child,
        project=session.get(NovelProject, workflow.project_id), error=error, csrf_token=csrf_token(request),
        token=str(uuid4()), profile=bound_profile(request, session, workflow.model_profile_version_id),
        usage=service.chain_usage(row.id) if row else None,
        differences=revision_diff(session, row.id) if diff else None), status_code=status)


def new_page(request, session, workflow_id, batch_id=None):
    workflow = session.get(GenerationWorkflow, workflow_id)
    if workflow is None:
        raise HTTPException(404, '来源工作流不存在')
    try:
        source = AuthorRevisionService(session).source_view(workflow.project_id, workflow.id, batch_id).model_dump(mode='json')
    except ValueError as error:
        raise HTTPException(409, f'暂不能修订：{error}') from None
    return page(request, session, source=source, data=dict(kind='content' if batch_id else 'plan',
        source_workflow_id=workflow.id, source_batch_id=batch_id, feedback=source['rejection_reason'],
        chapter_ordinals=[c['ordinal'] for c in source['chapters']], changes_plan=False))


@router.get('/workflows/{workflow_id}/revisions/new')
def new_plan(workflow_id: str, request: Request, session: Session = Depends(get_session)):
    return new_page(request, session, workflow_id)


@router.get('/batches/{batch_id}/revisions/new')
def new_content(batch_id: str, request: Request, session: Session = Depends(get_session)):
    batch = session.get(WritingBatch, batch_id)
    if not batch or not batch.source_workflow_id:
        raise HTTPException(409, '缺少完整来源工作流，不能修订')
    return new_page(request, session, batch.source_workflow_id, batch.id)


@router.get('/revisions/{revision_id}')
def get_revision(revision_id: str, request: Request, session: Session = Depends(get_session)):
    try:
        row = AuthorRevisionService(session).sync(revision_id)
    except ValueError:
        raise HTTPException(404, '修订任务不存在') from None
    return page(request, session, row=row)


@router.get('/revisions/{revision_id}/diff')
def get_diff(revision_id: str, request: Request, session: Session = Depends(get_session)):
    try:
        row = AuthorRevisionService(session).get(revision_id)
    except ValueError:
        raise HTTPException(404, '修订任务不存在') from None
    return page(request, session, row=row, diff=True)


@router.post('/projects/{project_id}/revisions')
def save_revision(project_id: str, request: Request, kind: str = Form(...), source_workflow_id: str = Form(...),
        source_batch_id: str = Form(''), feedback: str = Form(''), chapter_ordinals: list[int] = Form([]),
        changes_plan: bool = Form(False), session: Session = Depends(get_session), _csrf=Depends(require_csrf)):
    data = dict(kind=kind, source_workflow_id=source_workflow_id, source_batch_id=source_batch_id or None,
        feedback=feedback, chapter_ordinals=chapter_ordinals, changes_plan=changes_plan)
    service = AuthorRevisionService(session)
    try:
        source = service.source_view(project_id, source_workflow_id, source_batch_id or None).model_dump(mode='json')
    except ValueError:
        raise HTTPException(409, '来源不属于此项目或已不可修订') from None
    try:
        row = service.create_draft(project_id, RevisionDraftInput(**data), 'author')
    except ValueError:
        return page(request, session, source=source, data=data, error='请填写修改意见（最多16000字符），并正确选择本批章节。', status=422)
    return RedirectResponse(f'/revisions/{row.id}', 303)


@router.post('/revisions/{revision_id}/edit')
def edit_revision(revision_id: str, request: Request, feedback: str = Form(''), chapter_ordinals: list[int] = Form([]),
        changes_plan: bool = Form(False), expected_revision: int = Form(...), session: Session = Depends(get_session),
        _csrf=Depends(require_csrf)):
    service = AuthorRevisionService(session)
    row = service.get(revision_id)
    try:
        service.update_draft(row.id, RevisionDraftInput(kind=row.kind, source_workflow_id=row.source_workflow_id,
            source_batch_id=row.source_batch_id, feedback=feedback, chapter_ordinals=chapter_ordinals,
            changes_plan=changes_plan), expected_revision, 'author')
    except ValueError:
        return page(request, session, row=row, error='修改未保存：内容不合格或草稿已被其他操作更新。请核对后重新保存。', status=422,
            submitted=dict(feedback=feedback, chapter_ordinals=chapter_ordinals, changes_plan=changes_plan))
    return RedirectResponse(f'/revisions/{row.id}', 303)


@router.post('/revisions/{revision_id}/prepare')
def prepare_revision(revision_id: str, request: Request, expected_revision: int = Form(...), submission_token: str = Form(...),
        session: Session = Depends(get_session), _csrf=Depends(require_csrf)):
    service = AuthorRevisionService(session)
    try:
        service.prepare(revision_id, expected_revision, 'author', submission_token=submission_token)
    except ValueError:
        return page(request, session, row=service.get(revision_id), error='准备失败：来源、版本或项目占用已变化，请重新核对。原内容仍保留。', status=409)
    return RedirectResponse(f'/revisions/{revision_id}', 303)


@router.post('/revisions/{revision_id}/run')
def run_revision(revision_id: str, request: Request, request_token: str = Form(...), expected_workflow_revision: int = Form(...),
        provider_consent: str = Form(''), session: Session = Depends(get_session), _csrf=Depends(require_csrf)):
    service = AuthorRevisionService(session)
    row = service.get(revision_id)
    if provider_consent != 'yes':
        return page(request, session, row=row, error='请确认外发内容与可能产生的模型费用。', status=422)
    try:
        claimed = service.claim_run(row.id, request_token, expected_workflow_revision)
    except ValueError:
        return page(request, session, row=row, error='任务正在运行、状态已变化或上次调用尚未核对；未再次发送。', status=409)
    if claimed:
        workflow_id = row.child_workflow_id
        session.rollback()
        try:
            request.app.state.orchestrator_factory().run_until_blocked(workflow_id)
        except Exception:
            session.rollback()
            service.finish_run(revision_id, request_token, uncertain=True)
            return page(request, session, row=service.get(revision_id), error='执行中断，是否已发送及用量需核对；未自动重试。请查看工作流诊断。', status=409)
        service.finish_run(revision_id, request_token)
    return RedirectResponse(f'/revisions/{revision_id}', 303)


@router.post('/revisions/{revision_id}/reconcile-run')
def reconcile_run(revision_id: str, request: Request, confirmed: str = Form(''),
        session: Session = Depends(get_session), _csrf=Depends(require_csrf)):
    service = AuthorRevisionService(session)
    try:
        service.reconcile_run(revision_id, 'author', confirmed=confirmed == 'yes')
    except ValueError:
        return page(request, session, row=service.get(revision_id), error='无法解除回执：请先核对用量并确认旧执行已停止，处理工作流中的运行占用。当前服务仍在执行的提交不能解除。', status=409)
    return RedirectResponse(f'/revisions/{revision_id}', 303)
