from test_auto_correction_service import failed_review, proposal_for
from test_partial_approval_service import two_ready
from test_orchestrator import ready_project, session_factory, clock, response, make_orchestrator
from ainovel.providers.fake import FakeProvider
from ainovel.models import CorrectionCycle
from ainovel.services.automatic_correction import AutomaticCorrectionService
from ainovel.services.writing_maintenance import enable_maintenance


def test_opted_in_cycle_applies_rechecks_and_stops_at_author_gate(session, failed_review, session_factory, clock):
    w, seg, body, summary, plan = failed_review
    enable_maintenance(session, w.id, w.revision, 'author')
    service = AutomaticCorrectionService(session)
    assert service.maybe_start_automatic(w.id)
    provider = FakeProvider([
        response(proposal_for(body, summary, plan).model_dump(), 100),
        response({'passed': True, 'issues': [], 'evidence_queries': []}, 101)])
    result = make_orchestrator(session_factory, provider, clock).run_until_blocked(w.id)
    session.expire_all()
    cycle = session.query(CorrectionCycle).one()
    assert len(provider.requests) == 2
    assert cycle.status == 'DONE' and cycle.applied
    assert result.status == 'AWAITING_CONTENT_APPROVAL'
    assert not service.maybe_start_automatic(w.id)


def test_enable_does_not_reauthorize_existing_manual_cycle(session, failed_review):
    w, *_ = failed_review
    service = AutomaticCorrectionService(session)
    cycle = service.authorize(w.id, w.revision, 'author')
    enable_maintenance(session, w.id, w.revision, 'author')
    assert not service.maybe_start_automatic(w.id)
    session.refresh(cycle)
    assert 'automatic_maintenance_v1' not in cycle.bindings
    assert not cycle.proposal_reserved


def test_auto_failure_has_no_second_automatic_cycle(session, failed_review, session_factory, clock):
    from ainovel.providers.contracts import ProviderTimeout
    w, *_ = failed_review
    enable_maintenance(session, w.id, w.revision, 'author')
    service = AutomaticCorrectionService(session)
    assert service.maybe_start_automatic(w.id)
    provider = FakeProvider([ProviderTimeout('offline timeout')])
    runner = make_orchestrator(session_factory, provider, clock)
    runner.run_until_blocked(w.id)
    session.expire_all()
    assert not service.maybe_start_automatic(w.id)
    runner.run_until_blocked(w.id)
    assert len(provider.requests) == 1
    assert session.query(CorrectionCycle).one().status == 'AUTHOR'


def test_verified_local_match_only_calls_recheck(session, failed_review, session_factory, clock):
    from test_character_matching import add_card
    w, seg, body, summary, plan = failed_review
    add_card(session, w, body, summary)
    enable_maintenance(session, w.id, w.revision, 'author')
    assert AutomaticCorrectionService(session).maybe_start_automatic(w.id)
    provider = FakeProvider([response({'passed': True, 'issues': [], 'evidence_queries': []}, 101)])
    result = make_orchestrator(session_factory, provider, clock).run_until_blocked(w.id)
    session.expire_all()
    assert len(provider.requests) == 1
    assert result.status == 'AWAITING_CONTENT_APPROVAL'
    cycle = session.query(CorrectionCycle).one()
    assert cycle.status == 'DONE' and cycle.proposal_attempt_id is None
