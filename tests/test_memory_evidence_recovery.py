import json

import pytest
from sqlalchemy import select

from test_orchestrator import ready_project, session_factory, clock, make_orchestrator, response
from test_partial_approval_service import two_ready, second_draft
from ainovel.agents.memory_first import MemoryPatch
from ainovel.models import ModelAttempt, StoryMemoryEntry, WorkflowArtifact, WorkflowStep
from ainovel.providers.fake import FakeProvider
from ainovel.providers.contracts import ModelResponse
from ainovel.services.memory_first import MemoryFirstService, MemoryEvidenceError


def item(**values):
    return {'module': 'RECENT_EVENTS', 'subject': '城门', 'field': 'status',
            'value': '出现变化', 'quote': '正文中不存在的句子', 'active': True, **values}


def failed_memory(session, w, factory, clock):
    from ainovel.services.chapter_retry import authorize_chapter_retry
    service = MemoryFirstService(session)
    service.enable(w.id, w.revision, 'author')
    authorize_chapter_retry(session, w.id, w.revision, 'author', clock=clock, continue_generation=True)
    provider = FakeProvider([ModelResponse({'changes': [item()]}, None, 'memory-test', 17, 37, 50)])
    result = make_orchestrator(factory, provider, clock).run_until_blocked(w.id)
    session.expire_all()
    assert result.status == 'PAUSED_ATTEMPTS' and len(provider.requests) == 1
    attempt = session.scalar(select(ModelAttempt).join(WorkflowStep).where(
        WorkflowStep.workflow_id == w.id, WorkflowStep.kind == 'SUMMARIZING', WorkflowStep.ordinal == 2
    ).order_by(ModelAttempt.attempt_number.desc()))
    return service, attempt


def test_unique_whitespace_match_preserves_original_text():
    from ainovel.agents.memory_evidence import match_quote
    body = '前文。林舟\r\n  离开城门。后文。'
    start, quote = match_quote(body, '林舟 离开城门。')
    assert quote == '林舟\r\n  离开城门。' and body[start:start+len(quote)] == quote


@pytest.mark.parametrize('body,quote', [
    ('林舟没有离开城门。', '林舟离开城门。'),
    ('持有 1 0 枚金币。', '持有 10 枚金币。'),
    ('林舟\n离开。其他。林舟\t离开。', '林舟 离开。'),
])
def test_no_fuzzy_or_ambiguous_evidence_repair(body, quote):
    from ainovel.agents.memory_evidence import match_quote
    with pytest.raises(MemoryEvidenceError):
        match_quote(body, quote)


def test_error_identifies_item_without_copying_private_content(session, two_ready):
    s = MemoryFirstService(session); w = two_ready
    s.enable(w.id, w.revision, 'author')
    valid = item(quote=second_draft(session, w).text_content[:10])
    with pytest.raises(MemoryEvidenceError) as caught:
        s.materialize(w.id, 2, MemoryPatch(changes=[valid, item(field='other')]))
    assert caught.value.code == 'quote_not_found' and caught.value.index == 1
    assert '正文中不存在' not in str(caught.value)


def test_materialize_stores_exact_source_after_unique_layout_match(session, two_ready):
    from hashlib import sha256
    s = MemoryFirstService(session); w = two_ready
    s.enable(w.id, w.revision, 'author')
    body = second_draft(session, w)
    body.text_content = '林舟\r\n  离开城门。'
    body.payload = {**body.payload, 'body': body.text_content}
    body.content_hash = sha256(body.text_content.encode()).hexdigest()
    session.commit()
    patch = MemoryPatch(changes=[item(module='CHARACTERS', subject='林舟', quote='林舟 离开城门。')])
    result = s.materialize(w.id, 2, patch)
    assert result.state_delta['changes'][0]['quote'] == body.text_content
    assert patch.changes[0].quote == '林舟 离开城门。'
    assert not session.query(StoryMemoryEntry).count()


def test_character_evidence_still_requires_name_and_valid_identity(session, two_ready):
    s = MemoryFirstService(session); w = two_ready
    s.enable(w.id, w.revision, 'author')
    quote = second_draft(session, w).text_content[:10]
    for values, code in (({'subject': '不存在的人物姓名'}, 'subject_not_in_quote'),
                         ({'subject': quote[:2], 'entity_id': 'wrong-project-id'}, 'entity_mismatch')):
        with pytest.raises(MemoryEvidenceError) as caught:
            s.materialize(w.id, 2, MemoryPatch(changes=[item(module='CHARACTERS', quote=quote, **values)]))
        assert caught.value.code == code and caught.value.index == 0


def test_memory_issue_diagnostics_do_not_echo_untrusted_values():
    from ainovel.providers.diagnostics import ResponseFailure, FailureReason, safe_failure_detail
    error = ResponseFailure(FailureReason.MEMORY_EVIDENCE)
    error.memory_issue = {'code': 'sk-private', 'index': 'private-content', 'quote': 'sk-private'}
    assert 'sk-private' not in safe_failure_detail(error)
    assert 'private-content' not in safe_failure_detail(error)


def test_failed_patch_is_recoverable_but_not_memory_or_context(client, session, two_ready, session_factory, clock):
    from ainovel.services.context import ContextIndexService
    from test_workflow_web import csrf
    w = two_ready; body = second_draft(session, w); body_hash = body.content_hash
    service, attempt = failed_memory(session, w, session_factory, clock)
    assert '第 1 条' in attempt.error_detail and '引文未在正文中找到' in attempt.error_detail
    assert attempt.output_tokens == 37
    saved = service.recovery(w.id, 2)
    assert saved and saved['patch']['changes'][0]['quote'] == item()['quote']
    assert not session.query(StoryMemoryEntry).count()
    assert service.candidate_state(w.id, 3) == []
    recovery = session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.workflow_id == w.id,
        WorkflowArtifact.kind == 'memory_patch_recovery'))
    with pytest.raises(ValueError, match='not indexable'):
        ContextIndexService(session).index_workflow_artifact(recovery.id)
    page = client.get(f'/workflows/{w.id}/partial-review')
    assert page.status_code == 200 and '已保留待核对的记忆提取结果' in page.text
    assert item()['quote'] in page.text
    calls = w.model_calls_used
    data = {'csrf_token': csrf(client, f'/workflows/{w.id}'), 'expected_revision': w.revision,
            'ordinal': 2, 'body_hash': body_hash, 'confirm': 'yes',
            'changes': json.dumps([item(quote=body.text_content[:10])])}
    assert client.post(f'/workflows/{w.id}/memory-first/manual', data=data, follow_redirects=False).status_code == 303
    session.expire_all()
    assert w.status == 'PAUSED_AUTHOR_CONFIRMATION' and w.model_calls_used == calls
    assert service.recovery(w.id, 2) is None
    assert second_draft(session, w).content_hash == body_hash
    assert not session.query(StoryMemoryEntry).count()
    next_step = session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id == w.id,
        WorkflowStep.position == w.current_position))
    assert next_step.kind == 'WRITING' and next_step.ordinal == 3
    request = make_orchestrator(session_factory, FakeProvider([]), clock)._build_request(next_step)
    assert request.input_payload['candidate_state'][0]['value'] == item()['value']
    assert item()['quote'] not in json.dumps(request.input_payload, ensure_ascii=False)


def test_repeated_failures_replace_one_working_draft(session, two_ready, session_factory, clock):
    from ainovel.services.chapter_retry import authorize_chapter_retry
    w = two_ready; service, first = failed_memory(session, w, session_factory, clock)
    first_id = first.id
    authorize_chapter_retry(session, w.id, w.revision, 'author', clock=clock, continue_generation=True)
    provider = FakeProvider([response({'changes': [item(quote='另一处待核对引文')]}, 1)])
    make_orchestrator(session_factory, provider, clock).run_until_blocked(w.id)
    session.expire_all()
    rows = session.scalars(select(WorkflowArtifact).where(WorkflowArtifact.workflow_id == w.id,
        WorkflowArtifact.kind == 'memory_patch_recovery')).all()
    assert len(provider.requests) == 1 and len(rows) == 1
    assert service.recovery(w.id, 2)['attempt_id'] != first_id
    assert service.recovery(w.id, 2)['patch']['changes'][0]['quote'] == '另一处待核对引文'


def test_stale_or_deleted_recovery_never_reappears(session, two_ready, session_factory, clock):
    from ainovel.services.failure_history import clear_failure_details
    w = two_ready; service, attempt = failed_memory(session, w, session_factory, clock)
    row = session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.workflow_id == w.id,
        WorkflowArtifact.kind == 'memory_patch_recovery'))
    payload = row.payload
    row.payload = {**payload, 'body_hash': '0' * 64}; session.commit()
    assert service.recovery(w.id, 2) is None
    row.payload = payload; session.commit()
    assert service.recovery(w.id, 2)
    calls = w.model_calls_used; body_hash = second_draft(session, w).content_hash
    clear_failure_details(session, w.id, attempt_id=attempt.id)
    assert service.recovery(w.id, 2) is None
    assert not session.scalar(select(WorkflowArtifact.id).where(WorkflowArtifact.workflow_id == w.id,
        WorkflowArtifact.kind == 'memory_patch_recovery'))
    assert w.model_calls_used == calls and second_draft(session, w).content_hash == body_hash
