"""Read-only writing actions shared by the batch's author pages."""

from sqlalchemy import inspect, select

from ainovel.models import CorrectionCycle, NovelProject
from ainovel.services.chapter_retry import retry_candidate
from ainovel.services.llm_diagnostics import enforce_cooldown
from ainovel.services.partial_approval import PartialApprovalService, approved_through
from ainovel.services.workflows import WorkflowService


def writing_actions(session, workflow, step, segment, *, capacity, memory_recovery):
    actions = {
        'can_resume': False,
        'can_retry_chapter': False,
        'can_continue_generation': False,
        'can_continue_after_approval': False,
        'correction_pending': bool(step and step.kind == 'CORRECTING'),
    }
    if not workflow.status.startswith('PAUSED_') or memory_recovery:
        return actions
    if step and step.kind == 'REVIEWING' and inspect(session.connection()).has_table('correction_cycles'):
        actions['correction_pending'] = session.scalar(select(CorrectionCycle.id).where(
            CorrectionCycle.workflow_id == workflow.id,
            CorrectionCycle.review_step_id == step.id,
            CorrectionCycle.status != 'DONE',
        ).limit(1)) is not None
    if actions['correction_pending']:
        return actions
    if capacity and capacity['issue']:
        return actions
    service = WorkflowService(session)
    try:
        enforce_cooldown(session, workflow.id, service.clock.now())
    except ValueError:
        return actions
    actions['can_resume'] = service.can_resume(workflow.id)
    if workflow.status in {'PAUSED_ATTEMPTS', 'PAUSED_PROVIDER'}:
        try:
            _, retry_step, _ = retry_candidate(session, workflow.id, continue_generation=True)
        except ValueError:
            pass
        else:
            actions['can_continue_generation'] = True
            actions['can_retry_chapter'] = retry_step.kind == 'WRITING'
    if (workflow.status not in {'PAUSED_AUTHOR_CONFIRMATION', 'PAUSED_ATTEMPTS', 'PAUSED_PROVIDER'}
            or segment or not step
            or step.kind not in {'WRITING', 'VALIDATING_CHAPTER', 'SUMMARIZING', 'REVIEWING'}):
        return actions
    if not (actions['can_resume'] or actions['can_continue_generation']):
        return actions
    if not 0 < approved_through(session, workflow.id) < workflow.requested_chapters:
        return actions
    project = session.get(NovelProject, workflow.project_id)
    if not project or project.active_batch_id:
        return actions
    partial = PartialApprovalService(session)
    try:
        partial._assert_idle(workflow)
        partial._plan(workflow.id)
    except ValueError:
        return actions
    actions['can_continue_after_approval'] = True
    return actions
