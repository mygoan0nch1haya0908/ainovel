from datetime import timedelta

import pytest
from sqlalchemy import select
from test_orchestrator import ready_project, session_factory, clock
from test_partial_approval_service import two_ready, second_draft
from ainovel.agents.runner import AgentRunner
from ainovel.models import WorkflowStep, ModelAttempt
from ainovel.providers.fake import FakeProvider
from ainovel.providers.registry import ProviderRegistry
from ainovel.providers.contracts import ProviderTimeout
from ainovel.services.workflows import WorkflowService
from ainovel.services.chapter_retry import authorize_chapter_retry
from ainovel.workflows.orchestrator import WorkflowOrchestrator


def build(factory, **kwargs):
    return WorkflowOrchestrator(factory, ProviderRegistry({}), AgentRunner(), request_timeout_seconds=180, **kwargs)


@pytest.mark.parametrize('timeout', [0, -1, True, '600', float('nan'), float('inf'), 601])
def test_invalid_summary_timeout_is_rejected(session_factory, timeout):
    with pytest.raises(ValueError, match='summary'):
        build(session_factory, summary_request_timeout_seconds=timeout)


def test_summary_timeout_preserves_other_step_settings_and_legacy_default(session_factory):
    assert build(session_factory)._step_request_timeout('SUMMARIZING') == 180
    o = build(session_factory, summary_request_timeout_seconds=600,
              writer_request_timeout_seconds=900, coverage_request_timeout_seconds=600)
    assert o._step_request_timeout('SUMMARIZING') == 600
    assert o._step_request_timeout('WRITING') == 900
    assert o._step_request_timeout('VALIDATING_CHAPTER') == 600
    assert o._step_request_timeout('PLANNING') == o._step_request_timeout('REVIEWING') == 180


def test_summary_600_second_request_keeps_claim_and_timeout_stops_once(session, two_ready, session_factory, clock):
    w = two_ready
    body = second_draft(session, w)
    original_body = body.text_content
    old_usage = (w.actual_input_tokens, w.actual_output_tokens, w.model_calls_used)
    authorize_chapter_retry(session, w.id, w.revision, 'author', clock=clock, continue_generation=True)

    class InspectProvider(FakeProvider):
        def generate(self, request):
            assert request.timeout_seconds == 600
            with session_factory() as check:
                step = check.get(WorkflowStep, request.metadata['step_id'])
                assert step.kind == 'SUMMARIZING'
                assert step.lease_expires_at == clock.now() + timedelta(seconds=720)
                service = WorkflowService(check, clock=clock)
                assert service.recover_expired_claims(w.id, clock.now() + timedelta(seconds=601)) == 0
                assert service.claim_step(w.id, {'GENERATING_CHAPTERS'}, 'second-worker') is None
            return super().generate(request)

    provider = InspectProvider([ProviderTimeout('offline timeout', source='client', phase='response_body')])
    o = WorkflowOrchestrator(session_factory, ProviderRegistry({'fake': lambda: provider}), AgentRunner(),
                             clock=clock, request_timeout_seconds=180, summary_request_timeout_seconds=600)
    result = o.run_until_blocked(w.id)
    assert result.status == 'PAUSED_ATTEMPTS'
    assert len(provider.requests) == 1
    session.expire_all()
    attempt = session.scalar(select(ModelAttempt).where(ModelAttempt.step_id == provider.requests[0].metadata['step_id'])
                             .order_by(ModelAttempt.attempt_number.desc()))
    assert attempt.input_tokens is None and attempt.output_tokens is None
    assert attempt.error_code == 'client_timeout_response_body'
    assert (w.actual_input_tokens, w.actual_output_tokens, w.model_calls_used) == (*old_usage[:2], old_usage[2] + 1)
    assert body.text_content == original_body


@pytest.mark.parametrize('lease', [0, -1, True, 1.5])
def test_invalid_summary_lease_is_rejected(session, two_ready, lease):
    with pytest.raises(ValueError, match='summary'):
        WorkflowService(session).claim_step(two_ready.id, {'GENERATING_CHAPTERS'}, 'worker', summary_lease_seconds=lease)
