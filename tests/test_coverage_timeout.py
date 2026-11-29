from datetime import timedelta

from test_orchestrator import ready_project, session_factory, clock, response
from test_continue_generation import stopped, coverage
from ainovel.chapter_test import create_chapter_test_app
from ainovel.models import WorkflowStep
from ainovel.providers.fake import FakeProvider
from ainovel.providers.registry import ProviderRegistry
from ainovel.providers.diagnostics import ResponseFailure, FailureReason
from ainovel.services.chapter_retry import authorize_chapter_retry
from ainovel.services.workflows import WorkflowService


def test_test_app_coverage_has_600_seconds_and_safe_lease(session, ready_project, session_factory, clock):
    w = stopped(session, ready_project, session_factory, clock)
    authorize_chapter_retry(session, w.id, w.revision, 'author', clock=clock, continue_generation=True)

    observed_timeouts = []
    class CoverageProvider(FakeProvider):
        def generate(self, request):
            observed_timeouts.append(request.timeout_seconds)
            if request.metadata['agent_role'] == 'chapter_coverage_reviewer':
                assert request.timeout_seconds == 600
                with session_factory() as check:
                    service = WorkflowService(check)
                    step = check.get(WorkflowStep, request.metadata['step_id'])
                    assert (step.lease_expires_at - service.clock.now()).total_seconds() > 600
                    assert service.recover_expired_claims(w.id, service.clock.now() + timedelta(seconds=601)) == 0
            return super().generate(request)

    provider = CoverageProvider([response(coverage(), 5), ResponseFailure(FailureReason.TRUNCATED)])
    app = create_chapter_test_app(
        str(session.get_bind().url),
        provider_registry=ProviderRegistry({'fake': lambda: provider}),
    )
    try:
        result = app.state.orchestrator_factory().run_until_blocked(w.id)
        assert observed_timeouts[0] == 600
        assert result.status == 'PAUSED_PROVIDER'
        assert [r.timeout_seconds for r in provider.requests] == [600, 600]
    finally:
        app.state.engine.dispose()
