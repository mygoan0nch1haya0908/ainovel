from test_orchestrator import ready_project, session_factory, clock, response, make_orchestrator
from test_partial_approval_service import two_ready
from test_auto_correction_service import failed_review
from test_workflow_web import csrf
from ainovel.models import ModelAttempt
from ainovel.providers.fake import FakeProvider


def test_upgrade_is_local_and_backfill_requires_separate_consent(client, session, two_ready, session_factory, clock):
    w = two_ready
    page = f'/workflows/{w.id}/automatic-correction'
    endpoint = f'/workflows/{w.id}/maintenance/enable'
    before = session.query(ModelAttempt).count()
    assert client.get(page).status_code == 200
    assert session.query(ModelAttempt).count() == before
    data = {'expected_revision': w.revision}
    assert client.post(endpoint, data=data).status_code == 403
    data['csrf_token'] = csrf(client, page)
    assert client.post(endpoint, data=data, follow_redirects=False).status_code == 303
    assert session.query(ModelAttempt).count() == before
    assert client.post(endpoint, data=data).status_code == 422
    session.expire_all()
    data.update(expected_revision=w.revision, ordinals='1')
    endpoint = f'/workflows/{w.id}/character-memory/backfill'
    assert client.post(endpoint, data=data).status_code == 422
    provider = FakeProvider([response({'character_observations': []}, 100)])
    client.app.state.orchestrator_factory = lambda: make_orchestrator(session_factory, provider, clock)
    data['provider_consent'] = 'yes'
    assert client.post(endpoint, data=data, follow_redirects=False).status_code == 303
    assert len(provider.requests) == 1
    assert client.get(page).status_code == 200
    assert len(provider.requests) == 1


def test_creation_pages_explain_enabled_maintenance(client, session, ready_project):
    page = client.get(f'/projects/{ready_project.id}')
    assert 'automatic_maintenance' in page.text
    assert '有限自动纠错' in page.text


def test_continue_applies_saved_local_proposal_after_budget_restored(client, session, failed_review, session_factory, clock):
    from test_character_matching import add_card
    from ainovel.services.writing_maintenance import enable_maintenance
    from ainovel.services.automatic_correction import AutomaticCorrectionService
    from ainovel.models import CorrectionCycle
    w, seg, body, summary, plan = failed_review
    add_card(session, w, body, summary)
    enable_maintenance(session, w.id, w.revision, 'author')
    limit = w.model_call_limit
    w.model_call_limit = w.model_calls_used
    session.commit()
    AutomaticCorrectionService(session).maybe_start_automatic(w.id)
    cycle = session.query(CorrectionCycle).one()
    assert cycle.status == 'APPLY' and not cycle.applied
    w.model_call_limit = limit
    session.commit()
    provider = FakeProvider([response({'passed': True, 'issues': [], 'evidence_queries': []}, 100)])
    client.app.state.orchestrator_factory = lambda: make_orchestrator(session_factory, provider, clock)
    page = f'/workflows/{w.id}/automatic-correction'
    data = {'expected_revision': w.revision, 'provider_consent': 'yes', 'csrf_token': csrf(client, page)}
    result = client.post(f'/workflows/{w.id}/maintenance/continue', data=data, follow_redirects=False)
    assert result.status_code == 303
    assert len(provider.requests) == 1


def test_automatic_retry_consent_discloses_recheck_and_automatic_application(client, session, failed_review, session_factory, clock):
    from ainovel.services.writing_maintenance import enable_maintenance
    from ainovel.services.automatic_correction import AutomaticCorrectionService
    from ainovel.providers.contracts import ProviderTimeout
    w, *_ = failed_review
    enable_maintenance(session, w.id, w.revision, 'author')
    service = AutomaticCorrectionService(session)
    service.maybe_start_automatic(w.id)
    make_orchestrator(session_factory, FakeProvider([ProviderTimeout('offline')]), clock).run_until_blocked(w.id)
    page = client.get(f'/workflows/{w.id}/automatic-correction')
    assert '授权最多两次模型调用：一次提案和一次复检' in page.text
    assert '通过证据校验后自动应用修正' in page.text
    assert '生成后先让我确认' not in page.text
