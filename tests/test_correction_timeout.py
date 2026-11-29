from datetime import timedelta
from test_auto_correction_service import failed_review
from test_partial_approval_service import two_ready
from test_orchestrator import ready_project, session_factory, clock, make_orchestrator
from ainovel.providers.fake import FakeProvider
from ainovel.providers.contracts import ProviderTimeout
from ainovel.models import WorkflowStep
from ainovel.services.automatic_correction import AutomaticCorrectionService
from ainovel.services.workflows import WorkflowService


def test_correction_timeout_and_lease_allow_600_seconds(session, failed_review, session_factory, clock):
    w, *_ = failed_review
    service = AutomaticCorrectionService(session)
    cycle = service.authorize(w.id, w.revision, 'author')
    service.start(cycle.id, cycle.revision, 'author')

    class InspectProvider(FakeProvider):
        def generate(self, request):
            assert request.timeout_seconds == 600
            assert request.max_output_tokens == 16000
            with session_factory() as check:
                step = check.get(WorkflowStep, request.metadata['step_id'])
                assert step.lease_expires_at == clock.now() + timedelta(seconds=720)
                other = WorkflowService(check, clock=clock)
                assert other.recover_expired_claims(w.id, clock.now() + timedelta(seconds=601)) == 0
                assert other.claim_step(w.id, {'REVIEWING_BATCH'}, 'second-worker') is None
            return super().generate(request)

    provider = InspectProvider([ProviderTimeout('offline timeout')])
    result = make_orchestrator(session_factory, provider, clock).run_until_blocked(w.id)
    assert result.status == 'PAUSED_PROVIDER'
    assert len(provider.requests) == 1
