from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Query
from fastapi.responses import RedirectResponse
from sqlalchemy import select, func, case
from sqlalchemy.orm import Session, load_only
from ainovel.services.failure_history import failure_page, clear_failure_details
from ainovel.services.memory_first import policy as memory_policy

from ainovel.db import get_session
from ainovel.services.llm_diagnostics import diagnostic_rows
from ainovel.models.prompt import WorkflowPromptSnapshot
from ainovel.models.project import NovelProject
from ainovel.models.batch import WritingBatch
from ainovel.models.workflow import (
    GenerationWorkflow,
    ModelAttempt,
    PlanDecision,
    WorkflowArtifact,
    WorkflowStep,
)
from ainovel.services.projects import ProjectService
from ainovel.services.draft_repair import DraftRepairService, coverage_excerpt_is_valid
from ainovel.services.stages import StageService
from ainovel.services.workflows import (
    DEFAULT_BUDGETS,
    EXECUTABLE_WORKFLOW_STATUSES,
    WorkflowService,
)
from ainovel.web.routes import _project_page, templates
from ainovel.web.security import csrf_token, require_csrf
from ainovel.web.presentation import WORKFLOW_LABELS, RUN_LABELS, STEP_LABELS
from ainovel.web.profile_selection import selected_profile, bound_profile


router = APIRouter()


@router.post('/workflows/{workflow_id}/output-capacity')
def change_output_capacity(workflow_id:str, expected_revision:int=Form(...), limit:int=Form(...),
                           session:Session=Depends(get_session), _csrf:None=Depends(require_csrf)):
    from ainovel.services.output_capacity import update_output_capacity, OutputCapacityBlocked
    try:
        update_output_capacity(session,workflow_id,expected_revision,limit,'author')
    except (ValueError,PermissionError,OutputCapacityBlocked):
        raise HTTPException(409,'未更改容量：请刷新确认任务已暂停且无未结束调用，并检查模型容量和任务剩余预算。已有正文已保留。') from None
    return RedirectResponse(f'/workflows/{workflow_id}#output-capacity',status_code=303)


@router.post('/workflows/{workflow_id}/memory-first')
def memory_first_settings(workflow_id:str, expected_revision:int=Form(...), digest_enabled:str=Form(''),
                          session:Session=Depends(get_session), _csrf:None=Depends(require_csrf)):
    from ainovel.services.memory_first import MemoryFirstService
    try:
        MemoryFirstService(session).enable(workflow_id,expected_revision,'author',digest_enabled=digest_enabled=='yes')
    except (ValueError,PermissionError):
        raise HTTPException(409,'未更改：请确认工作流已暂停且没有未结束调用，刷新后再试。') from None
    return RedirectResponse(f'/workflows/{workflow_id}#workflow-next-step',status_code=303)


@router.post('/workflows/{workflow_id}/memory-first/manual')
def manual_memory(workflow_id:str, expected_revision:int=Form(...),ordinal:int=Form(...),body_hash:str=Form(...),
                  changes:str=Form(...),confirm_no_changes:str=Form(''),confirm:str=Form(''),
                  entity_id:str=Form(''),
                  session:Session=Depends(get_session),_csrf:None=Depends(require_csrf)):
    import json
    from ainovel.services.partial_approval import PartialApprovalService
    from ainovel.agents.memory_evidence import MemoryEvidenceError, issue_detail
    try:
        if confirm!='yes': raise ValueError('confirmation required')
        values=json.loads(changes)
        if entity_id:
            from ainovel.models import CharacterEntity
            entity=session.get(CharacterEntity,entity_id)
            w=_workflow_row(session,workflow_id)
            if not entity or entity.project_id!=w.project_id: raise ValueError('unknown character')
            matched=False
            for value in values:
                if value.get('module')=='CHARACTERS' and value.get('subject')==entity.name:
                    value['entity_id']=entity.id;matched=True
            if not matched: raise ValueError('selected character not in patch')
        PartialApprovalService(session).confirm_summary(workflow_id,ordinal,expected_revision,body_hash,'',
            {'_memory_version':1,'changes':values},'author',confirm_no_changes=confirm_no_changes=='yes')
    except MemoryEvidenceError as error:
        raise HTTPException(422,'未保存：'+issue_detail(error.issue)+' 请返回审阅页修正后提交。') from None
    except (ValueError,PermissionError,AttributeError,TypeError):
        raise HTTPException(422,'未保存：请检查字段、逐字引文、正文版本和无变化确认。刷新页面后可重新提交。') from None
    return RedirectResponse(f'/workflows/{workflow_id}#workflow-next-step',status_code=303)


@router.get('/workflows/{workflow_id}/failures')
def failure_history(workflow_id: str, request: Request, page: int = Query(0, ge=0, le=100000),
                    session: Session = Depends(get_session)):
    workflow = _workflow_row(session, workflow_id)
    attempts, total = failure_page(session, workflow_id, page)
    steps = {s.id:s for s in session.scalars(select(WorkflowStep).where(WorkflowStep.workflow_id == workflow_id))}
    return templates.TemplateResponse(request=request, name='failure_history.html', context={
        'workflow':workflow, 'failed_attempts':[{'attempt':a,'step':steps[a.step_id]} for a in attempts],
        'failure_total':total, 'failure_page':page, 'step_labels':STEP_LABELS,
        'llm_diagnostics':{d.get('attempt_id'):d['diagnostic'] for d in diagnostic_rows(session,workflow_id,[a.id for a in attempts])},
        'csrf_token':csrf_token(request), 'work_draft_by_ordinal':{},
    })


@router.post('/workflows/{workflow_id}/failures/{attempt_id}/delete')
def delete_failure(workflow_id: str, attempt_id: str, request: Request, confirm: str = Form(''),
                   session: Session = Depends(get_session), _csrf: None = Depends(require_csrf)):
    _workflow_row(session,workflow_id)
    if confirm != 'yes': raise HTTPException(422, '请确认仅清理失败详情')
    try:
        clear_failure_details(session,workflow_id,attempt_id=attempt_id)
    except ValueError:
        raise HTTPException(422, '仅可清理本工作流已结束的失败记录；运行中或已清理的记录不可删除') from None
    return RedirectResponse(f'/workflows/{workflow_id}#failure-attempts-heading',status_code=303)


@router.post('/workflows/{workflow_id}/failures/clear-older')
def clear_older_failures(workflow_id: str, request: Request, confirm: str = Form(''),
                         session: Session = Depends(get_session), _csrf: None = Depends(require_csrf)):
    _workflow_row(session,workflow_id)
    if confirm != 'yes': raise HTTPException(422, '请确认仅清理更早的失败详情')
    try:
        clear_failure_details(session,workflow_id,older=True)
    except ValueError:
        raise HTTPException(422, '存在运行中请求，请等待结束后清理') from None
    return RedirectResponse(f'/workflows/{workflow_id}#failure-attempts-heading',status_code=303)


def _workflow_row(session: Session, workflow_id: str) -> GenerationWorkflow:
    workflow = session.get(GenerationWorkflow, workflow_id)
    if workflow is None:
        raise HTTPException(status_code=404, detail="工作流不存在")
    project = session.get(NovelProject, workflow.project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="项目不存在")
    return workflow


def _workflow_context(
    request: Request,
    session: Session,
    workflow_id: str,
) -> dict[str, object]:
    can_cancel = WorkflowService(session).can_cancel(workflow_id)
    workflow = _workflow_row(session, workflow_id)
    project = session.get(NovelProject, workflow.project_id)
    assert project is not None
    steps = session.scalars(
        select(WorkflowStep)
        .where(WorkflowStep.workflow_id == workflow.id)
        .order_by(WorkflowStep.position)
    ).all()
    step_by_id = {step.id: step for step in steps}
    attempts = session.scalars(
        select(ModelAttempt)
        .options(load_only(ModelAttempt.step_id, ModelAttempt.attempt_number, ModelAttempt.status,
            ModelAttempt.provider_response_id, ModelAttempt.input_tokens, ModelAttempt.output_tokens,
            ModelAttempt.latency_ms, ModelAttempt.error_code))
        .where(ModelAttempt.step_id.in_(step_by_id))
        .order_by(ModelAttempt.created_at, ModelAttempt.id)
    ).all() if step_by_id else []
    failed, failure_total = failure_page(session, workflow_id)
    # Prefer the step's active artifact. Legacy records without an active pointer
    # still get one latest display version per kind/ordinal, never every payload.
    display_kinds = ('batch_plan', 'chapter_draft', 'chapter_coverage', 'batch_review')
    active_ids = [s.active_artifact_id for s in steps if s.active_artifact_id]
    ranked = select(WorkflowArtifact.id, func.row_number().over(
        partition_by=(WorkflowArtifact.kind, WorkflowArtifact.ordinal),
        order_by=(case((WorkflowArtifact.id.in_(active_ids), 0), else_=1),
                  WorkflowArtifact.created_at.desc(), WorkflowArtifact.id.desc()),
    ).label('version_rank')).where(
        WorkflowArtifact.workflow_id == workflow.id,
        WorkflowArtifact.kind.in_(display_kinds),
    ).subquery()
    artifacts = session.scalars(
        select(WorkflowArtifact)
        .where(WorkflowArtifact.id.in_(select(ranked.c.id).where(ranked.c.version_rank == 1)))
        .order_by(WorkflowArtifact.created_at, WorkflowArtifact.id)
    ).all()
    snapshots = session.scalars(
        select(WorkflowPromptSnapshot)
        .where(WorkflowPromptSnapshot.workflow_id == workflow.id)
        .order_by(WorkflowPromptSnapshot.role)
    ).all()
    decisions = session.scalars(
        select(PlanDecision)
        .where(PlanDecision.workflow_id == workflow.id)
        .order_by(PlanDecision.created_at, PlanDecision.id)
    ).all()

    plan = next(
        (artifact for artifact in artifacts if artifact.kind == "batch_plan"),
        None,
    )
    plan_chapters = [] if plan is None else plan.payload.get("chapters", [])
    if not isinstance(plan_chapters, list):
        plan_chapters = []
    review_issues: list[str] = []
    for artifact in artifacts:
        if artifact.kind != "batch_review":
            continue
        issues = artifact.payload.get("issues", [])
        if isinstance(issues, list):
            review_issues.extend(issue for issue in issues if isinstance(issue, str))
    candidate_chapters = [
        {
            "title": artifact.payload.get("title", ""),
            "body": artifact.payload.get("body", artifact.text_content or ""),
            "visible_char_count": artifact.visible_char_count,
            "ordinal": artifact.ordinal,
        }
        for artifact in artifacts
        if artifact.kind == "chapter_draft"
        and isinstance(artifact.payload.get("title"), str)
        and isinstance(artifact.payload.get("body", artifact.text_content), str)
    ]
    from ainovel.services.partial_approval import legacy_batch, active_segment
    legacy = legacy_batch(session, workflow.id) if workflow.candidate_batch_id is None else None
    candidate_batch_id = workflow.candidate_batch_id or (legacy.id if legacy else None)
    candidate_batch = (
        session.get(WritingBatch, candidate_batch_id)
        if candidate_batch_id is not None
        else None
    )
    candidate_batch_status = candidate_batch.status if candidate_batch else None
    work_drafts = DraftRepairService(session).list_for_workflow(workflow.id)
    work_draft_by_ordinal = {draft.ordinal: draft for draft in work_drafts}
    coverage_rows = []
    for artifact in artifacts:
        if artifact.kind != "chapter_coverage":
            continue
        draft = work_draft_by_ordinal.get(artifact.ordinal)
        for key, label in (("goal", "目标覆盖"), ("ending_hook", "章末钩子覆盖")):
            verdict = artifact.payload.get(key, {})
            if not isinstance(verdict, dict):
                verdict = {}
            excerpt = verdict.get("excerpt")
            issues = verdict.get("issues", [])
            coverage_rows.append({
                "ordinal": artifact.ordinal, "label": label,
                "passed": verdict.get("passed") is True,
                "excerpt": excerpt if isinstance(excerpt, str) else "",
                "excerpt_valid": coverage_excerpt_is_valid(draft.body if draft else None, excerpt),
                "issues": [issue for issue in issues if isinstance(issue, str) and issue.strip()]
                if isinstance(issues, list) else [],
            })
    promoted_ordinals = {
        chapter["ordinal"] for chapter in candidate_chapters
        if isinstance(chapter["ordinal"], int)
    }
    work_draft_rows = []
    for draft in work_drafts:
        if draft.ordinal not in promoted_ordinals:
            state = "unaccepted"
        elif workflow.status == "COMPLETED" or candidate_batch_status == "approved":
            state = "finished_history"
        elif workflow.status == "REJECTED" or candidate_batch_status == "rejected":
            state = "author_rejected"
        else:
            state = "promoted"
        work_draft_rows.append({"draft": draft, "state": state})
    stage_context = StageService(session).workflow_context(workflow.id)
    usage_complete = all(
        attempt.input_tokens is not None and attempt.output_tokens is not None
        for attempt in attempts
    )
    known_input_tokens = sum(attempt.input_tokens or 0 for attempt in attempts)
    known_output_tokens = sum(attempt.output_tokens or 0 for attempt in attempts)
    from ainovel.services.output_capacity import capacity_status
    output_capacity = capacity_status(session,workflow)
    current=next((s for s in steps if s.position==workflow.current_position),None)
    review_segment = active_segment(session, workflow.id)
    from ainovel.web.writing_actions import writing_actions
    from ainovel.services.author_edits import open_edit, unfinished_recheck
    author_edit_pending=open_edit(session,workflow.id) or unfinished_recheck(session,workflow.id)
    from ainovel.services.memory_first import MemoryFirstService
    recovery=MemoryFirstService(session).recovery(workflow.id,current.ordinal) if current and current.kind=='SUMMARIZING' else None
    from ainovel.services.creation_first import enabled as creation_enabled, interventions, open_blockers
    intervention_rows=interventions(session,workflow.id)
    recovery_reports=[{'ordinal':s.ordinal,'report':report} for s in steps
        if s.kind=='SUMMARIZING' and s.status=='COMPLETED'
        and (report:=MemoryFirstService(session).recovery_report(workflow.id,s.ordinal))]

    return {
        **writing_actions(session, workflow, current, review_segment,
                          capacity=output_capacity, memory_recovery=recovery),
        'author_edit_pending':author_edit_pending,
        'chapter_progress':{'ordinal':current.ordinal if current and current.ordinal and current.ordinal>0 else None,
            'kind':{'WRITING':'生成正文','VALIDATING_CHAPTER':'检查正文','SUMMARIZING':'整理章节记忆','PLANNING':'准备计划',
                    'AUTHOR_EDIT':'按审阅意见准备局部修改','REVIEWING':'审阅正文','CORRECTING':'处理纠错','CREATING_CANDIDATE_BATCH':'准备审批'}.get(current.kind,'等待作者操作') if current else '已完成',
            'completed':sum(1 for s in steps if s.kind=='WRITING' and s.status=='COMPLETED')},
        'memory_recovery':recovery,
        'memory_recovery_reports':recovery_reports,
        'creation_first_enabled':creation_enabled(session,workflow.id),
        'intervention_count':sum(1 for row in intervention_rows for item in row.payload['items'] if item['status'] in ('OPEN','DEFERRED')),
        'intervention_blocking':open_blockers(session,workflow.id),
        "request": request,
        "workflow": workflow,
        "output_capacity": output_capacity,
        "memory_first_settings": memory_policy(session,workflow.id),
        "bound_profile": bound_profile(request, session, workflow.model_profile_version_id),
        "workflow_labels": WORKFLOW_LABELS,
        "run_label": RUN_LABELS.get(workflow.status, "继续生成"),
        "progress_step": (
            4 if workflow.status in {"AWAITING_CONTENT_APPROVAL", "COMPLETED"}
            else 3 if any(decision.decision == "approved" for decision in decisions)
            else 2 if plan_chapters else 1
        ),
        "project": project,
        "steps": steps,
        'llm_diagnostics':{d.get('attempt_id'):d['diagnostic'] for d in diagnostic_rows(session,workflow_id,[a.id for a in failed])},
        'failed_attempts': [{'attempt':a,'step':step_by_id[a.step_id]} for a in failed],
        'failure_total': failure_total,
        'failure_page': 0,
        "attempt_rows": [
            {"attempt": attempt, "step": step_by_id[attempt.step_id]}
            for attempt in attempts
        ],
        "artifacts": artifacts,
        "snapshots": snapshots,
        "decisions": decisions,
        "plan_chapters": plan_chapters,
        "review_issues": review_issues,
        "coverage_rows": coverage_rows,
        "candidate_chapters": candidate_chapters,
        "work_drafts": work_drafts,
        "work_draft_rows": work_draft_rows,
        "work_draft_by_ordinal": work_draft_by_ordinal,
        "stage_context": stage_context,
        "step_labels": STEP_LABELS,
        "usage_complete": usage_complete,
        "known_input_tokens": known_input_tokens,
        "known_output_tokens": known_output_tokens,
        "csrf_token": csrf_token(request),
        "can_run": workflow.status in EXECUTABLE_WORKFLOW_STATUSES,
        "can_cancel": can_cancel,
        "candidate_batch_id": candidate_batch_id,
        "candidate_batch_status": candidate_batch_status,
        "review_segment": review_segment,
        "is_paused": workflow.status.startswith("PAUSED_"),
        "chapter_test_mode": bool(
            getattr(request.app.state, "chapter_test_mode", False)
        ),
    }


def _workflow_page(
    request: Request,
    session: Session,
    workflow_id: str,
    error: str | None = None,
    status_code: int = 200,
) -> object:
    context = _workflow_context(request, session, workflow_id)
    context["error"] = error
    return templates.TemplateResponse(
        request,
        "workflow.html",
        context,
        status_code=status_code,
    )


def _start_error_message(error: ValueError) -> str:
    message = str(error)
    if message == "model name is required":
        return "模型名称不能为空"
    if message == "requested chapters must be between 1 and 5":
        return "计划章节数必须在 1 至 5 之间"
    if message == "project requires an approved constitution":
        return "请先确认创作宪法"
    if message == "project requires a current official outline":
        return "请先创建并确认官方大纲"
    if message in {"project already has an active workflow", "project already has an active batch"}:
        return "项目已有活动工作流或候选批次"
    return "工作流启动失败，请检查项目状态"


@router.get("/workflows/{workflow_id}")
def workflow_page(
    workflow_id: str,
    request: Request,
    session: Session = Depends(get_session),
) -> object:
    return _workflow_page(request, session, workflow_id)


@router.post("/projects/{project_id}/workflows")
def create_workflow(
    project_id: str,
    request: Request,
    provider_name: str = Form(""),
    model_name: str = Form(""),
    model_profile_version_id: str = Form(""),
    provider_consent: str = Form(""),
    requested_chapters: str = Form(""),
    automatic_maintenance: str = Form(""),
    session: Session = Depends(get_session),
    _csrf: None = Depends(require_csrf),
) -> object:
    try:
        ProjectService(session).get(project_id)
    except ValueError as error:
        raise HTTPException(status_code=404, detail="项目不存在") from error
    workflow_form = {"provider_name": provider_name, "model_name": model_name,
                     "model_profile_version_id": model_profile_version_id,
                     "requested_chapters": requested_chapters}
    try:
        count = int(requested_chapters)
    except ValueError:
        return _project_page(
            request, session, project_id, "计划章节数必须是整数", 422, workflow_form=workflow_form
        )
    required_count = getattr(request.app.state, "required_workflow_chapters", None)
    if model_profile_version_id:
        try:
            view = selected_profile(request, session, model_profile_version_id, provider_consent)
            provider_name, model_name = "compatible", view.model_name
        except ValueError:
            return _project_page(request, session, project_id, "请选择可用配置并确认将小说内容发送给目标服务商", 422,
                                 workflow_form=workflow_form)
    if required_count is not None and count != required_count:
        return _project_page(
            request, session, project_id, "单章测试仅允许生成 1 章", 422, workflow_form=workflow_form
        )
    if not request.app.state.provider_registry.contains(provider_name):
        return _project_page(request, session, project_id, "Provider 未配置", 422, workflow_form=workflow_form)
    try:
        workflow = WorkflowService(session).start(
            project_id,
            provider_name,
            model_name,
            count,
            getattr(request.app.state, "workflow_budgets", DEFAULT_BUDGETS),
            model_profile_version_id=model_profile_version_id or None,
            automatic_maintenance=automatic_maintenance == 'yes',
            memory_first=True,
            generation_version=2,
            creation_first=True,
        )
    except (ValueError, PermissionError) as error:
        return _project_page(
            request,
            session,
            project_id,
            _start_error_message(error),
            422,
            workflow_form=workflow_form,
        )
    return RedirectResponse(f"/workflows/{workflow.id}", status_code=303)


@router.post("/workflows/{workflow_id}/run")
def run_workflow(
    workflow_id: str,
    request: Request,
    provider_consent: str = Form(""),
    session: Session = Depends(get_session),
    _csrf: None = Depends(require_csrf),
) -> object:
    workflow = _workflow_row(session, workflow_id)
    from ainovel.models import AuthorRevision
    from ainovel.services.author_revisions import AuthorRevisionService
    revision = session.scalar(select(AuthorRevision).where(AuthorRevision.child_workflow_id == workflow_id))
    if revision and AuthorRevisionService(session).sync(revision.id).status != 'APPROVED':
        return RedirectResponse(f'/revisions/{revision.id}', status_code=303)
    if workflow.model_profile_version_id and provider_consent != "yes":
        return _workflow_page(request, session, workflow_id, "请确认将小说内容发送给此版本目标服务商", 422)
    session.rollback()
    try:
        result = request.app.state.orchestrator_factory().run_until_blocked(workflow_id)
    except (ValueError, PermissionError):
        return _workflow_page(
            request, session, workflow_id, "工作流当前无法运行", 422
        )
    if result.status == 'AWAITING_CONTENT_APPROVAL':
        from ainovel.services.partial_approval import active_segment
        session.expire_all()
        if active_segment(session, workflow_id):
            return RedirectResponse(f'/workflows/{workflow_id}/partial-review', status_code=303)
        if result.candidate_batch_id:
            return RedirectResponse(f'/batches/{result.candidate_batch_id}', status_code=303)
    return RedirectResponse(f"/workflows/{workflow_id}", status_code=303)


@router.post("/workflows/{workflow_id}/plan/approve")
def approve_plan(
    workflow_id: str,
    request: Request,
    session: Session = Depends(get_session),
    _csrf: None = Depends(require_csrf),
) -> object:
    _workflow_row(session, workflow_id)
    try:
        WorkflowService(session).approve_plan(workflow_id, "author")
    except (ValueError, PermissionError):
        return _workflow_page(
            request, session, workflow_id, "计划批准失败，状态已变化", 422
        )
    return RedirectResponse(f"/workflows/{workflow_id}", status_code=303)


@router.post("/workflows/{workflow_id}/plan/reject")
def reject_plan(
    workflow_id: str,
    request: Request,
    reason: str = Form(""),
    session: Session = Depends(get_session),
    _csrf: None = Depends(require_csrf),
) -> object:
    _workflow_row(session, workflow_id)
    try:
        WorkflowService(session).reject_plan(workflow_id, reason, "author")
    except (ValueError, PermissionError):
        return _workflow_page(
            request, session, workflow_id, "计划驳回失败，请填写原因并检查状态", 422
        )
    return RedirectResponse(f"/workflows/{workflow_id}", status_code=303)


@router.post("/workflows/{workflow_id}/resume")
def resume_workflow(
    workflow_id: str,
    request: Request,
    session: Session = Depends(get_session),
    _csrf: None = Depends(require_csrf),
) -> object:
    _workflow_row(session, workflow_id)
    try:
        WorkflowService(session).resume(workflow_id)
    except (ValueError, PermissionError):
        return _workflow_page(
            request, session, workflow_id, "此暂停状态不能恢复", 422
        )
    return RedirectResponse(f"/workflows/{workflow_id}", status_code=303)


@router.post('/workflows/{workflow_id}/retry-chapter')
def retry_chapter(workflow_id: str, request: Request, expected_revision: int = Form(...),
                  provider_consent: str = Form(''), session: Session = Depends(get_session),
                  _csrf: None = Depends(require_csrf)):
    _workflow_row(session, workflow_id)
    if provider_consent != 'yes':
        return _workflow_page(request, session, workflow_id, '请确认核对用量并授权本章一次模型调用', 422)
    from ainovel.services.chapter_retry import authorize_chapter_retry
    try:
        authorize_chapter_retry(session, workflow_id, expected_revision, 'author')
    except (ValueError, PermissionError):
        return _workflow_page(request, session, workflow_id, '无法追加重试：状态、计划、输入或剩余预算已变化，请刷新检查', 422)
    # One step only: no automatic repair, review, following chapter or retry loop.
    session.rollback()
    try:
        request.app.state.orchestrator_factory().advance(workflow_id)
    except (ValueError, PermissionError):
        return _workflow_page(request, session, workflow_id, '本次执行未完成，请核对任务状态与用量，不要重复提交', 422)
    return RedirectResponse(f'/workflows/{workflow_id}', status_code=303)


@router.post('/workflows/{workflow_id}/continue-generation')
def continue_generation(workflow_id: str, request: Request, expected_revision: int = Form(...),
                        provider_consent: str = Form(''), session: Session = Depends(get_session),
                        _csrf: None = Depends(require_csrf)):
    _workflow_row(session, workflow_id)
    if provider_consent != 'yes':
        return _workflow_page(request, session, workflow_id, '请核对用量并授权继续本批生成，可能进行多次模型调用', 422)
    from ainovel.services.chapter_retry import authorize_chapter_retry
    try:
        authorize_chapter_retry(session, workflow_id, expected_revision, 'author', continue_generation=True)
    except (ValueError, PermissionError):
        return _workflow_page(request, session, workflow_id, '无法继续：状态、计划、输入或剩余预算已变化，请刷新检查', 422)
    session.rollback()
    try:
        request.app.state.orchestrator_factory().run_until_blocked(workflow_id)
    except (ValueError, PermissionError):
        return _workflow_page(request, session, workflow_id, '执行已停止，请核对任务状态与用量，不要重复提交', 422)
    return RedirectResponse(f'/workflows/{workflow_id}', status_code=303)


@router.post("/workflows/{workflow_id}/reconcile")
def reconcile_workflow(
    workflow_id: str,
    request: Request,
    session: Session = Depends(get_session),
    _csrf: None = Depends(require_csrf),
) -> object:
    _workflow_row(session, workflow_id)
    try:
        WorkflowService(session).reconcile_batch_decision(workflow_id)
    except (ValueError, PermissionError):
        return _workflow_page(
            request, session, workflow_id, "候选批次对账失败，状态已变化", 422
        )
    return RedirectResponse(f"/workflows/{workflow_id}", status_code=303)


@router.post("/workflows/{workflow_id}/cancel")
def cancel_workflow(
    workflow_id: str,
    request: Request,
    session: Session = Depends(get_session),
    _csrf: None = Depends(require_csrf),
) -> object:
    _workflow_row(session, workflow_id)
    try:
        WorkflowService(session).cancel(workflow_id, "author")
    except (ValueError, PermissionError):
        return _workflow_page(
            request, session, workflow_id,
            "无法取消：状态或所有权已变化；已有候选批次请先完成正文审批并同步结果。", 422,
        )
    return RedirectResponse(f"/workflows/{workflow_id}", status_code=303)


@router.post("/projects/{project_id}/providers/diagnose")
def diagnose_provider(
    project_id: str,
    request: Request,
    provider_name: str = Form(""),
    model_name: str = Form(""),
    model_profile_version_id: str = Form(""),
    session: Session = Depends(get_session),
    _csrf: None = Depends(require_csrf),
) -> object:
    try:
        ProjectService(session).get(project_id)
    except ValueError as error:
        raise HTTPException(status_code=404, detail="项目不存在") from error
    if not request.app.state.provider_registry.contains(provider_name):
        return _project_page(request, session, project_id, "Provider 未配置", 422)
    try:
        if provider_name != "compatible" and model_profile_version_id:
            raise ValueError("legacy provider cannot use a model profile")
        provider = (
            request.app.state.provider_resolver.resolve(
                provider_name, model_name.strip(),
                model_profile_version_id=model_profile_version_id or None,
            )
            if provider_name == "compatible"
            else request.app.state.provider_registry.get(provider_name)
        )
    except Exception:
        return _project_page(
            request,
            session,
            project_id,
            diagnostic={
                "available": False,
                "message": "诊断失败：Provider 当前不可用或未配置",
                "models": (),
            },
        )

    try:
        diagnostic = provider.diagnose(model_name.strip() or None)
    except Exception:
        safe_result = {
            "available": False,
            "message": "诊断失败：Provider 当前不可用或未配置",
            "models": (),
        }
    else:
        safe_result = {
            "available": diagnostic.available,
            "message": (
                "诊断成功：Provider 可用"
                if diagnostic.available
                else "诊断失败：Provider 当前不可用或未配置"
            ),
            "models": diagnostic.models,
        }
    return _project_page(
        request,
        session,
        project_id,
        diagnostic=safe_result,
    )

from ainovel.web.memory_recovery_routes import router as memory_recovery_router
router.include_router(memory_recovery_router)
from ainovel.web.creation_first_routes import router as creation_first_router
router.include_router(creation_first_router)
