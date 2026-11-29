from sqlalchemy import select
from test_chapter_retry import exhausted
from test_orchestrator import ready_project, session_factory, clock
from ainovel.models import WorkflowStep, WorkflowPromptSnapshot
from ainovel.services.workflows import WorkflowService


def test_coverage_budget_uses_its_snapshot_without_changing_batch_review(session, ready_project, session_factory, clock):
    w = exhausted(session, ready_project, session_factory, clock)
    snapshot = session.scalar(select(WorkflowPromptSnapshot).where(
        WorkflowPromptSnapshot.workflow_id == w.id, WorkflowPromptSnapshot.role == 'chapter_coverage_reviewer'))
    snapshot.parameters = {**snapshot.parameters, 'max_output_tokens':16000}
    session.commit()
    service = WorkflowService(session)
    coverage = session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id == w.id, WorkflowStep.kind == 'VALIDATING_CHAPTER').limit(1))
    review = session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id == w.id, WorkflowStep.kind == 'REVIEWING'))
    assert service._step_token_budget(w,coverage) == (w.reviewer_input_tokens,16000)
    assert service._step_token_budget(w,review) == (w.reviewer_input_tokens,w.reviewer_output_tokens)
