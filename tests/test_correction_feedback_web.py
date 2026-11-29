from copy import deepcopy

import pytest
from sqlalchemy import select

from test_orchestrator import ready_project, session_factory, clock, response, make_orchestrator
from test_partial_approval_service import two_ready, second_draft
from test_auto_correction_service import failed_review, proposal_for
from test_workflow_web import csrf
from test_continue_generation import coverage
from test_draft_repair import body_with_evidence
from ainovel.models import CorrectionCycle, ModelAttempt, WorkflowStep, WorkflowArtifact, Chapter
from ainovel.providers.fake import FakeProvider
from ainovel.providers.contracts import ProviderTimeout
from ainovel.services.automatic_correction import AutomaticCorrectionService
from ainovel.services.writing_maintenance import enable_maintenance


def test_failure_feedback_shows_detail_without_making_a_request(client, session, failed_review, session_factory, clock):
    w, seg, body, summary, plan = failed_review
    service = AutomaticCorrectionService(session)
    cycle = service.authorize(w.id, w.revision, 'author')
    service.start(cycle.id, cycle.revision, 'author')
    value = proposal_for(body, summary, plan).model_dump()
    value['corrections'][0]['path'] = '/body'
    provider = FakeProvider([response(value, 100)])
    make_orchestrator(session_factory, provider, clock).run_until_blocked(w.id)
    session.expire_all()
    count = session.query(ModelAttempt).count()
    page = client.get(f'/workflows/{w.id}/automatic-correction')
    assert '纠错提案未通过格式校验' in page.text
    assert 'corrections.0.path' in page.text
    assert '未应用任何修改' in page.text
    assert f'/correction-cycles/{cycle.id}/retry' in page.text
    assert len(provider.requests) == 1 and session.query(ModelAttempt).count() == count


def test_old_unknown_fields_explain_missing_historical_detail(client, session, failed_review, session_factory, clock):
    w, *_ = failed_review
    s = AutomaticCorrectionService(session)
    cycle = s.authorize(w.id, w.revision, 'author'); s.start(cycle.id, cycle.revision, 'author')
    make_orchestrator(session_factory, FakeProvider([ProviderTimeout('offline')]), clock).run_until_blocked(w.id)
    session.expire_all()
    attempt = session.get(ModelAttempt, cycle.proposal_attempt_id)
    attempt.error_detail = '[schema_mismatch] unknown_field.0.unknown_field'
    session.commit()
    page = client.get(f'/workflows/{w.id}/automatic-correction')
    assert '该字段未保留或已脱敏' in page.text


@pytest.mark.parametrize('passed', [True, False])
def test_correction_feedback_distinguishes_application_from_recheck(client, session, failed_review, session_factory, clock, passed):
    w, seg, body, summary, plan = failed_review
    enable_maintenance(session, w.id, w.revision, 'author')
    s = AutomaticCorrectionService(session); s.maybe_start_automatic(w.id)
    provider = FakeProvider([response(proposal_for(body, summary, plan).model_dump(), 100),
        response({'passed': passed, 'issues': [] if passed else ['雇主仍有身份冲突'], 'evidence_queries': []}, 101)])
    make_orchestrator(session_factory, provider, clock).run_until_blocked(w.id)
    page = client.get(f'/workflows/{w.id}/automatic-correction')
    assert '已应用的修改' in page.text
    assert '旧名' in page.text and '新名' in page.text
    if passed:
        assert '纠错复检通过' in page.text
        assert f'href="/workflows/{w.id}/partial-review"' in page.text
    else:
        assert '复检未通过' in page.text
        assert '雇主仍有身份冲突' in page.text
        assert '纠错复检通过' not in page.text
    assert len(provider.requests) == 2


@pytest.mark.parametrize('local_narrative', [False, True])
def test_correction_approval_can_continue_existing_bodies_and_reach_next_writer(client, session, failed_review, session_factory, clock, local_narrative):
    w, seg, body, summary, plan = failed_review
    if local_narrative:
        from test_local_correction_service import narrative_sources
        narrative_sources(session, failed_review)
    # failed_review prepends an identity label to the test body: keep its metadata honest.
    from ainovel.services.counting import count_visible_characters
    from ainovel.services.author_revisions import fingerprint
    body.visible_char_count = count_visible_characters(body.payload['body'])
    plan.content_hash = fingerprint(dict(kind=plan.kind, ordinal=plan.ordinal, text_content=plan.text_content,
        payload=plan.payload, visible_char_count=plan.visible_char_count))
    seg.plan_hash = plan.content_hash
    session.commit()
    before = deepcopy((body.payload, second_draft(session, w).payload, plan.payload))
    enable_maintenance(session, w.id, w.revision, 'author')
    s = AutomaticCorrectionService(session); s.maybe_start_automatic(w.id)
    proposal_responses = [] if local_narrative else [response(proposal_for(body, summary, plan).model_dump(), 100)]
    provider = FakeProvider(proposal_responses + [response({'passed': True, 'issues': [], 'evidence_queries': []}, 101),
        response(coverage(), 102),
        response({'summary': '第二章摘要', 'state_delta': {}, 'character_observations': []}, 102),
        response({'title': '第三章', 'body': body_with_evidence(5200)}, 103),
        ProviderTimeout('offline stop after next writer')])
    client.app.state.orchestrator_factory = lambda: make_orchestrator(session_factory, provider, clock)
    if local_narrative:
        cycle = session.scalar(select(CorrectionCycle).where(CorrectionCycle.workflow_id == w.id))
        assert cycle.status == 'APPLY' and not cycle.proposal_reserved
        assert client.post(f'/correction-cycles/{cycle.id}/confirm', data={
            'csrf_token': csrf(client, f'/workflows/{w.id}/automatic-correction'), 'expected_revision': w.revision,
            'provider_consent': 'yes', 'identity_confirmed': 'yes'}, follow_redirects=False).status_code == 303
    else:
        make_orchestrator(session_factory, provider, clock).run_until_blocked(w.id)
    session.expire_all()
    review_path = f'/workflows/{w.id}/partial-review'
    assert client.post(f'/approval-segments/{seg.id}/approve', data={
        'csrf_token': csrf(client, review_path), 'expected_revision': seg.revision}, follow_redirects=False).status_code == 303
    session.expire_all()
    assert w.status == 'PAUSED_AUTHOR_CONFIRMATION'
    outcome = client.get(f'/workflows/{w.id}/automatic-correction').text
    assert '本轮审阅章节已批准保存' in outcome
    assert '等待作者审批' not in outcome
    endpoint = f'/workflows/{w.id}/maintenance/continue'
    for path in (review_path, f'/workflows/{w.id}', f'/workflows/{w.id}/automatic-correction'):
        page = client.get(path)
        assert page.status_code == 200
        assert page.text.count(f'action="{endpoint}"') == 1
        assert '继续未完成章节写作' in page.text
        assert f'href="{path}" aria-current="page"' in page.text
    data = {'csrf_token': csrf(client, review_path), 'expected_revision': w.revision}
    assert client.post(endpoint, data=data).status_code == 422
    correction_calls = 1 if local_narrative else 2
    assert len(provider.requests) == correction_calls
    data['provider_consent'] = 'yes'
    result = client.post(endpoint, data=data, follow_redirects=False)
    assert result.status_code == 303
    assert result.headers['location'] == f'/workflows/{w.id}'
    session.expire_all()
    assert w.status == 'PAUSED_ATTEMPTS'  # old attempt counts must still stop dispatch
    assert f'action="{endpoint}"' in client.get(review_path).text
    data['expected_revision'] = w.revision
    assert client.post(endpoint, data=data, follow_redirects=False).status_code == 303
    session.expire_all()
    assert [r.metadata['agent_role'] for r in provider.requests][correction_calls:correction_calls+3] == ['chapter_coverage_reviewer', 'chapter_summarizer', 'chapter_writer']
    writer = session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id == w.id,
        WorkflowStep.kind == 'WRITING', WorkflowStep.ordinal == 3))
    assert writer.status == 'COMPLETED'
    assert (body.payload, second_draft(session, w).payload, plan.payload) == before
    assert session.query(Chapter).filter(Chapter.status == 'official').count() == 1
    count = len(provider.requests)
    assert client.post(endpoint, data=data).status_code == 422
    assert len(provider.requests) == count


def test_full_batch_correction_links_to_existing_batch_approval(client, session, ready_project, session_factory, clock):
    from test_orchestrator import plan_payload, chapter_body
    from ainovel.services.workflows import WorkflowService, DEFAULT_BUDGETS
    from ainovel.services.partial_approval import PartialApprovalService
    payload = plan_payload(1)
    payload['chapters'][0]['goal'] = '雇主：新名。'
    provider = FakeProvider([
        response(payload, 1), response({'title': '第一章', 'body': '雇主：新名。' + chapter_body(1)}, 2),
        response({'summary': '摘要', 'state_delta': {'雇主': '旧名'}}, 3),
        response({'passed': False, 'issues': ['姓名记录“旧名”有误，需要核对对应身份'], 'evidence_queries': []}, 4)])
    w = WorkflowService(session, clock=clock).start(ready_project.id, 'fake', 'scripted', 1, DEFAULT_BUDGETS)
    runner = make_orchestrator(session_factory, provider, clock)
    runner.advance(w.id)
    WorkflowService(session, clock=clock).approve_plan(w.id, 'author')
    runner.run_until_blocked(w.id)
    session.expire_all()
    partial = PartialApprovalService(session)
    body = partial._artifact(w.id, 'chapter_draft', 1)
    summary = partial._artifact(w.id, 'chapter_summary_delta', 1)
    plan = partial._plan(w.id)
    service = AutomaticCorrectionService(session)
    cycle = service.authorize(w.id, w.revision, 'author'); service.start(cycle.id, cycle.revision, 'author')
    correction_provider = FakeProvider([response(proposal_for(body, summary, plan).model_dump(), 5),
        response({'passed': True, 'issues': [], 'evidence_queries': []}, 6)])
    runner = make_orchestrator(session_factory, correction_provider, clock)
    runner.run_until_blocked(w.id); session.expire_all()
    service.confirm(cycle.id, w.revision, 'author')
    runner.run_until_blocked(w.id); session.expire_all()
    assert w.status == 'AWAITING_CONTENT_APPROVAL'
    page = client.get(f'/workflows/{w.id}/automatic-correction')
    assert f'href="/batches/{w.candidate_batch_id}"' in page.text
    assert f'class="button" href="/workflows/{w.id}/partial-review"' not in page.text
    assert len(correction_provider.requests) == 2
