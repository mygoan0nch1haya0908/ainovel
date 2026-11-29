from html.parser import HTMLParser

from test_auto_correction_service import failed_review
from test_partial_approval_service import two_ready
from test_orchestrator import ready_project, session_factory, clock, make_orchestrator, response
from test_workflow_web import csrf
from test_local_correction_service import narrative_sources
from ainovel.providers.fake import FakeProvider
from ainovel.providers.contracts import ProviderTimeout
from ainovel.services.automatic_correction import AutomaticCorrectionService


class VisibleText(HTMLParser):
    def __init__(self):
        super().__init__(); self.closed = 0; self.parts = []; self.stack = []
    def handle_starttag(self, tag, attrs):
        if tag == 'details':
            hidden = 'open' not in dict(attrs)
            self.stack.append(hidden); self.closed += hidden
    def handle_endtag(self, tag):
        if tag == 'details' and self.stack:
            self.closed -= self.stack.pop()
    def handle_data(self, data):
        if not self.closed: self.parts.append(data)


def test_author_failure_view_keeps_raw_diagnostics_out_of_default_content(client, session, failed_review, session_factory, clock):
    w, *_ = failed_review
    service = AutomaticCorrectionService(session)
    cycle = service.authorize(w.id, w.revision, 'author'); service.start(cycle.id, cycle.revision, 'author')
    provider = FakeProvider([ProviderTimeout('offline')])
    make_orchestrator(session_factory, provider, clock).run_until_blocked(w.id)
    page = client.get(f'/workflows/{w.id}/automatic-correction')
    visible = VisibleText(); visible.feed(page.text); text = ''.join(visible.parts)
    assert 'provider_timeout' not in text and 'FAILED' not in text and 'tokens' not in text
    assert f'/correction-cycles/{cycle.id}/retry' in page.text
    assert '开发诊断' in page.text and 'provider_timeout' in page.text
    assert len(provider.requests) == 1


def test_narrative_confirmation_route_cannot_be_bypassed_by_continue(client, session, failed_review, session_factory, clock):
    narrative_sources(session, failed_review)
    w, *_ = failed_review
    service = AutomaticCorrectionService(session)
    cycle = service.authorize(w.id, w.revision, 'author'); service.start(cycle.id, cycle.revision, 'author')
    path = f'/workflows/{w.id}/automatic-correction'
    page = client.get(path)
    assert 'name="identity_confirmed"' in page.text
    assert '旧名' in page.text and '新名' in page.text
    provider = FakeProvider([response({'passed': True, 'issues': [], 'evidence_queries': []}, 999)])
    client.app.state.orchestrator_factory = lambda: make_orchestrator(session_factory, provider, clock)
    data = {'csrf_token': csrf(client, path), 'expected_revision': w.revision, 'provider_consent': 'yes'}
    assert client.post(f'/workflows/{w.id}/maintenance/continue', data=data).status_code == 422
    assert client.post(f'/correction-cycles/{cycle.id}/confirm', data=data).status_code == 422
    assert provider.requests == []
    data['identity_confirmed'] = 'yes'
    assert client.post(f'/correction-cycles/{cycle.id}/confirm', data=data, follow_redirects=False).status_code == 303
    session.expire_all()
    assert cycle.applied and cycle.status == 'DONE'
    assert len(provider.requests) == 1
    assert '审阅并批准正文' in client.get(path).text


def test_no_context_page_offers_review_instead_of_broken_retry(client, session, failed_review):
    from ainovel.models import WorkflowArtifact
    from ainovel.services.partial_approval import fingerprint
    w, *_ = failed_review
    service = AutomaticCorrectionService(session)
    cycle = service.authorize(w.id, w.revision, 'author')
    review = session.get(WorkflowArtifact, cycle.bindings['review_id'])
    review.payload = {**review.payload, 'issues': ['请检查叙述是否自然']}
    cycle.bindings = {**cycle.bindings, 'review_hash': fingerprint(review.payload)}
    session.commit(); service.start(cycle.id, cycle.revision, 'author')
    page = client.get(f'/workflows/{w.id}/automatic-correction')
    assert f'/correction-cycles/{cycle.id}/retry' not in page.text
    assert f'action="/workflows/{w.id}/maintenance/continue"' not in page.text
    assert '返回章节审阅' in page.text
