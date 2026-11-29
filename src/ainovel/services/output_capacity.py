"""Per-call capacity, separate from cumulative usage and input selection.

Only bounded numeric attempt evidence is read. No failed text enters a prompt.
"""
from math import ceil
from sqlalchemy import select, func

from ainovel.providers.contracts import ProviderError
from ainovel.models import AuditEvent, ModelAttempt, WorkflowArtifact, WorkflowStep


class OutputCapacityBlocked(ProviderError):
    pass


BLOCKED_MESSAGE = ('输出已连续截断或达到当前容量边界；已保留完成的正文。'
                   '请在“输出容量与恢复”调整当前步骤容量，或在已完成章节审阅页人工补齐记忆。'
                   '不会重复发送相同容量的请求，累计预算不会自动增加。')


def allocate_output(kind, ceiling, *, source_chars=0, history=(), model_limit=None):
    if type(ceiling) is not int or ceiling <= 0:
        raise ValueError('output ceiling must be a positive integer')
    maximum = min(ceiling, model_limit) if model_limit is not None else ceiling
    # Novel prose, plans and reviews keep their explicit phase capacity. State
    # extraction scales with the source, including room for JSON and evidence.
    target = (ceil((2048 + source_chars * 1.25) / 1024) * 1024
              if kind == 'SUMMARIZING' and source_chars else ceiling)
    if history:
        # A transport/format failure after expansion is not evidence that less
        # space now suffices. Keep the last selected capacity for this step.
        target = max(target, history[0]['limit'])
    recent = []
    for attempt in history[:3]:
        if not attempt['truncated']:
            break
        recent.append(attempt)
    if recent:
        previous = recent[0]
        if (maximum <= previous['limit'] or
                len(recent) >= 3 and ceiling <= previous['ceiling']):
            raise OutputCapacityBlocked(BLOCKED_MESSAGE)
        target = max(target, previous['limit'] * 2)
    return min(maximum, target)


def recent_attempts(session, step):
    attempts = session.scalars(select(ModelAttempt).where(
        ModelAttempt.step_id == step.id, ModelAttempt.status != 'RUNNING'
    ).order_by(ModelAttempt.attempt_number.desc()).limit(3)).all()
    rows = []
    for attempt in attempts:
        event = session.scalar(select(AuditEvent).where(
            AuditEvent.entity_id == attempt.id, AuditEvent.action == 'model_output_capacity'))
        if not event:
            break  # Older calls have no trustworthy capacity evidence.
        rows.append({**event.details,
                     'actual_output_tokens': attempt.output_tokens, 'status': attempt.status,
                     'attempt_number': attempt.attempt_number})
    return rows


def step_output(session, workflow, step, ceiling, *, model_limit=None, strict=True):
    chars = 0
    if step.kind == 'SUMMARIZING':
        chars = session.scalar(select(func.length(WorkflowArtifact.text_content)).join(
            WorkflowStep, WorkflowStep.active_artifact_id == WorkflowArtifact.id).where(
            WorkflowStep.workflow_id == workflow.id, WorkflowStep.kind == 'WRITING',
            WorkflowStep.ordinal == step.ordinal, WorkflowStep.status == 'COMPLETED')) or 0
    try:
        return allocate_output(step.kind, ceiling, source_chars=chars,
                               history=recent_attempts(session, step), model_limit=model_limit)
    except OutputCapacityBlocked:
        if strict:
            raise
        # Reservation stays conservative even when dispatch is blocked.
        return min(ceiling, model_limit) if model_limit is not None else ceiling


PHASES = {
    'PLANNING': ('planner', 'batch_planner'),
    'WRITING': ('writer', 'chapter_writer'),
    'SUMMARIZING': ('summarizer', 'chapter_summarizer'),
    'REVIEWING': ('reviewer', 'batch_reviewer'),
    'VALIDATING_CHAPTER': (None, 'chapter_coverage_reviewer'),
    'EXTRACTING_CHARACTERS': (None, 'character_extractor'),
    'CORRECTING': (None, 'summary_corrector'),
}


def capacity_status(session, workflow):
    from ainovel.models import ModelProfileVersion
    from ainovel.services.workflows import WorkflowService
    step = session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id == workflow.id,
        WorkflowStep.position == workflow.current_position))
    if not step or step.kind not in PHASES:
        return None
    input_limit, ceiling = WorkflowService(session)._configured_step_token_budget(workflow, step)
    reserved_input, _ = WorkflowService(session)._step_token_budget(workflow, step)
    profile = session.get(ModelProfileVersion, workflow.model_profile_version_id) if workflow.model_profile_version_id else None
    model_limit = profile.output_limit if profile else None
    issue = None
    try:
        selected = step_output(session,workflow,step,ceiling,model_limit=model_limit)
    except OutputCapacityBlocked:
        selected = None
        issue = BLOCKED_MESSAGE
    if selected is not None and workflow.generation_version == 2 and (
            workflow.model_call_limit is None or workflow.model_calls_used >= workflow.model_call_limit or
            workflow.total_input_token_limit is None or workflow.actual_input_tokens + reserved_input > workflow.total_input_token_limit or
            workflow.total_output_token_limit is None or workflow.actual_output_tokens + selected > workflow.total_output_token_limit):
        issue = '当前任务剩余预算不足。请先审阅并保存已完成章节；容量设置不会增加任务总预算。'
    return {'kind':step.kind, 'ceiling':ceiling, 'selected':selected, 'issue':issue,
            'model_limit':model_limit, 'input_limit':input_limit,
            'recent':recent_attempts(session,step)}


def update_output_capacity(session, workflow_id, revision, limit, actor):
    """Author changes capacity only; no dispatch, reset, approval or schema change."""
    from uuid import uuid4
    from ainovel.models import ModelProfileVersion, WorkflowPromptSnapshot
    from ainovel.context.budget import effective_input_capacity
    from ainovel.services.partial_approval import PartialApprovalService
    from ainovel.services.workflows import WorkflowService
    try:
        if type(limit) is not int or not 0 < limit <= 64000:
            raise ValueError('容量须为 1–64000 的整数。')
        w = PartialApprovalService(session)._lock(workflow_id,revision,actor,allow_segment=True,
            require_plan=False,allow_context_pause=True)
        if session.scalar(select(WorkflowStep.id).where(WorkflowStep.workflow_id == w.id,
                (WorkflowStep.lease_owner.is_not(None) | WorkflowStep.lease_expires_at.is_not(None)))):
            raise ValueError('调用尚未结束，请等待结束后调整。')
        step = session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id == w.id,
            WorkflowStep.position == w.current_position))
        if not step or step.kind not in PHASES:
            raise ValueError('当前步骤不支持容量调整，请返回创作页。')
        prefix, role = PHASES[step.kind]
        roles = [role] + (['chapter_summarizer_characters'] if step.kind == 'SUMMARIZING' else [])
        snapshots = list(session.scalars(select(WorkflowPromptSnapshot).where(
            WorkflowPromptSnapshot.workflow_id == w.id,WorkflowPromptSnapshot.role.in_(roles))))
        if not any(s.role == role for s in snapshots):
            raise ValueError('当前步骤的提示配置缺失。')
        profile = session.get(ModelProfileVersion,w.model_profile_version_id) if w.model_profile_version_id else None
        if not profile or profile.model_name != w.model_name:
            raise ValueError('请先配置与当前模型一致的容量档案。')
        if limit > profile.output_limit:
            raise ValueError('超过模型档案的单次输出能力，请先核对模型能力。')
        input_limit, previous = WorkflowService(session)._configured_step_token_budget(w,step)
        effective_input_capacity(input_limit,profile.context_limit,limit)
        from ainovel.services.chapter_retry import has_retry_grant
        planning_retry = step.kind == 'PLANNING' and (
            limit > previous or has_retry_grant(session,step,step.attempt_count+1))
        if prefix:
            setattr(w,prefix+'_output_tokens',limit)
        for snapshot in snapshots:
            snapshot.parameters = {**snapshot.parameters,'max_output_tokens':limit,'output_capacity_v1':True}
        reserved_input, reserved_output = WorkflowService(session)._step_token_budget(w,step)
        step_output(session,w,step,limit,model_limit=profile.output_limit)
        if w.generation_version == 2 and (
                w.model_call_limit is None or w.model_calls_used >= w.model_call_limit or
                w.total_input_token_limit is None or w.actual_input_tokens + reserved_input > w.total_input_token_limit or
                w.total_output_token_limit is None or w.actual_output_tokens + reserved_output > w.total_output_token_limit):
            raise ValueError('任务总预算不足，请先保存已完成章节；本操作不会扩大总预算。')
        w.revision += 1
        session.add(AuditEvent(id=str(uuid4()),project_id=w.project_id,entity_type='workflow',entity_id=w.id,
            action='output_capacity_updated',actor=actor,details={'kind':step.kind,'previous':previous,
            'ceiling':limit,'next_output_capacity':reserved_output,'revision':w.revision,
            'step_id':step.id,'attempt_number':step.attempt_count+1,'planning_retry':planning_retry}))
        session.commit()
        return w
    except Exception:
        session.rollback()
        raise
