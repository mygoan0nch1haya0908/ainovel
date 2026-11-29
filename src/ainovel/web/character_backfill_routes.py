"""Author-controlled policy upgrade, bounded backfill and continuation."""
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from ainovel.db import get_session
from ainovel.models import WorkflowStep
from ainovel.web.security import require_csrf
from ainovel.web.automatic_correction_routes import back

router = APIRouter()


@router.post('/character-backfills/{job_id}/recover')
def recover_backfill(job_id: str, request: Request, expected_revision: int = Form(...),
                     provider_consent: str = Form(''), session: Session = Depends(get_session),
                     _csrf: None = Depends(require_csrf)):
    from ainovel.models import CharacterBackfillJob
    from ainovel.services.character_backfill import CharacterBackfillService
    if provider_consent != 'yes':
        raise HTTPException(422, '请核对旧请求停止，授权从已保存结果继续剩余补提取；未知请求不会重发。')
    job = session.get(CharacterBackfillJob, job_id)
    if not job:
        raise HTTPException(404, '补提取记录不存在')
    workflow_id = job.workflow_id
    try:
        CharacterBackfillService(session).recover(job_id, expected_revision, 'author')
        if job.status == 'ACTIVE':
            session.rollback()
            request.app.state.orchestrator_factory().run_until_blocked(workflow_id)
    except (ValueError, PermissionError):
        session.rollback()
        raise HTTPException(422, '无可恢复的已保存结果，或旧调用仍未核对结束；没有重发请求。') from None
    return back(workflow_id)


@router.post('/workflows/{workflow_id}/maintenance/enable')
def enable(workflow_id: str, expected_revision: int = Form(...),
           session: Session = Depends(get_session), _csrf: None = Depends(require_csrf)):
    from ainovel.services.writing_maintenance import enable_maintenance
    try:
        enable_maintenance(session, workflow_id, expected_revision, 'author')
    except ValueError:
        raise HTTPException(422, '未启用：请确认任务已暂停且没有未结束调用，并刷新版本。') from None
    return back(workflow_id)


@router.post('/workflows/{workflow_id}/character-memory/backfill')
def backfill(workflow_id: str, request: Request, expected_revision: int = Form(...),
             ordinals: str = Form(''), provider_consent: str = Form(''),
             session: Session = Depends(get_session), _csrf: None = Depends(require_csrf)):
    if provider_consent != 'yes':
        raise HTTPException(422, '请授权将所选章节正文发送给当前模型，每章至多一次调用，可能收费。')
    from ainovel.services.character_backfill import CharacterBackfillService
    try:
        numbers = [int(n.strip()) for n in ordinals.replace('，', ',').split(',')]
        job = CharacterBackfillService(session).prepare(workflow_id, numbers, expected_revision, 'author')
        if job.status == 'ACTIVE':
            session.rollback()
            request.app.state.orchestrator_factory().run_until_blocked(workflow_id)
    except (ValueError, PermissionError):
        session.rollback()
        raise HTTPException(422, '未继续补提取：请选择 1–5 个已有正文章节，检查任务状态、版本及预算后刷新。没有重置历史计数。') from None
    return back(workflow_id)


@router.post('/workflows/{workflow_id}/maintenance/continue')
def continue_writing(workflow_id: str, request: Request, expected_revision: int = Form(...),
                     provider_consent: str = Form(''), session: Session = Depends(get_session),
                     _csrf: None = Depends(require_csrf)):
    if provider_consent != 'yes':
        raise HTTPException(422, '请核对旧请求已停止并授权继续调用，可能产生费用。')
    from ainovel.services.partial_approval import PartialApprovalService
    from ainovel.services.automatic_correction import AutomaticCorrectionService
    from ainovel.services.workflows import WorkflowService, MAX_STEP_ATTEMPTS
    from ainovel.services.chapter_retry import authorize_chapter_retry
    continuing_correction = False
    try:
        w = PartialApprovalService(session)._lock(workflow_id, expected_revision, 'author', allow_segment=True)
        step = session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id == w.id,
            WorkflowStep.position == w.current_position))
        correction = AutomaticCorrectionService(session)
        from ainovel.models import CorrectionCycle
        saved = session.scalar(select(CorrectionCycle).where(
            CorrectionCycle.workflow_id == w.id, CorrectionCycle.review_step_id == step.id,
            CorrectionCycle.status == 'APPLY', CorrectionCycle.applied.is_(False))) if step else None
        if saved:
            continuing_correction = True
            correction.apply_and_recheck(saved.id, w.revision, 'author')
        elif step and step.kind == 'CORRECTING':
            continuing_correction = True
            cycle = correction.for_step(step.id)
            if cycle.status == 'AUTHOR' and not cycle.applied:
                correction.retry(cycle.id, w.revision, 'author')
            elif cycle.status == 'APPLY':
                correction.apply_and_recheck(cycle.id, w.revision, 'author')
            else:
                correction.recover(cycle.id, w.revision, 'author')
        elif w.status == 'PAUSED_REVIEW':
            continuing_correction = True
            if not correction.maybe_start_automatic(w.id):
                raise ValueError('requires author review or exhausted automatic cycle')
        elif step and step.kind in {'WRITING', 'VALIDATING_CHAPTER', 'SUMMARIZING', 'REVIEWING'}:
            count = step.protocol_failure_count if w.generation_version == 2 and step.kind == 'WRITING' else step.attempt_count
            if count >= MAX_STEP_ATTEMPTS and w.status in {'PAUSED_PROVIDER', 'PAUSED_ATTEMPTS'}:
                authorize_chapter_retry(session, w.id, w.revision, 'author', continue_generation=True)
            else:
                WorkflowService(session).resume(w.id)
        else:
            raise ValueError('no safe continuation')
        session.rollback()
        request.app.state.orchestrator_factory().run_until_blocked(workflow_id)
    except (ValueError, PermissionError):
        session.rollback()
        raise HTTPException(422, '当前不能安全继续：请核对未完成调用、剩余预算或待作者处理的证据冲突。计划与正文均保留，未重置自动纠错额度。') from None
    return back(workflow_id) if continuing_correction else RedirectResponse(f'/workflows/{workflow_id}',status_code=303)
