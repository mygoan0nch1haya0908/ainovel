from test_auto_correction_service import failed_review
from test_partial_approval_service import two_ready
from test_orchestrator import ready_project, session_factory, clock, make_orchestrator
from ainovel.providers.fake import FakeProvider
from ainovel.providers.contracts import ProviderTimeout
from ainovel.models import WorkflowStep, WorkflowPromptSnapshot
from ainovel.services.automatic_correction import AutomaticCorrectionService
from ainovel.services.workflows import WorkflowService
from sqlalchemy import select


def test_existing_corrector_snapshot_uses_independent_output_budget(session, failed_review, session_factory, clock):
    w, *_ = failed_review
    service = AutomaticCorrectionService(session)
    cycle = service.authorize(w.id, w.revision, 'author')
    service.start(cycle.id, cycle.revision, 'author')
    snapshot = session.scalar(select(WorkflowPromptSnapshot).where(
        WorkflowPromptSnapshot.workflow_id == w.id,
        WorkflowPromptSnapshot.role == 'summary_corrector'))
    snapshot.parameters = {**snapshot.parameters, 'max_output_tokens': 4000}
    session.commit()
    step = session.get(WorkflowStep, cycle.bindings['proposal_step_id'])
    reviewer_budget = w.reviewer_output_tokens
    assert WorkflowService(session)._step_token_budget(w, step)[1] == 16000
    provider = FakeProvider([ProviderTimeout('test timeout')])
    make_orchestrator(session_factory, provider, clock).run_until_blocked(w.id)
    assert len(provider.requests) == 1
    assert provider.requests[0].max_output_tokens == 16000
    session.refresh(w)
    assert w.reviewer_output_tokens == reviewer_budget
