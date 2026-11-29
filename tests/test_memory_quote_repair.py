import json
from hashlib import sha256

import pytest
from sqlalchemy import select

from test_orchestrator import ready_project, session_factory, clock
from test_partial_approval_service import two_ready, second_draft
from test_memory_evidence_recovery import failed_memory, item
from ainovel.agents.memory_evidence import match_quote, MemoryEvidenceError
from ainovel.models import AuditEvent, ChapterDraftRepair, StoryMemoryEntry, WorkflowArtifact, WorkflowStep
from ainovel.services.partial_approval import PartialApprovalService
from ainovel.services.workflows import WorkflowService


def test_chinese_nested_quote_style_is_matched_to_exact_original():
    body = '他说：招魂解释得了‘回来’，解释不了‘活着’。'
    start, quote = match_quote(body, '招魂解释得了“回来”，解释不了“活着”。')
    assert quote == body[start:] and '‘' in quote


def test_quote_style_repair_rejects_multiple_matches_and_changed_words():
    with pytest.raises(MemoryEvidenceError):
        match_quote('他说‘回来’。他说“回来”。', '他说「回来」。')
    with pytest.raises(MemoryEvidenceError):
        match_quote('他说‘没有回来’。', '他说“已经回来”。')


@pytest.mark.parametrize('body,quote', [
    ('"林舟昨夜登门。留下委托。"', '"林舟昨夜登门。"'),
    ('"先查证据，"他说，"本案由我主办。暂不外传。"', '"先查证据，"他说，"本案由我主办。"'),
    ('“林舟昨夜登门。留下委托。”', '“林舟昨夜登门。”'),
])
def test_extra_closing_quote_on_excerpt_is_repaired_to_unique_original(body, quote):
    start, original = match_quote(body, quote)
    assert original == quote[:-1]
    assert body[start:start+len(original)] == original


@pytest.mark.parametrize('body,quote', [
    ('"林舟没有登门。继续记录。"', '"林舟已经登门。"'),
    ('"林舟登门。随后离去。"', '"林舟登门！"'),
    ('"林舟昨夜登门。继续。"又说"林舟昨夜登门。再继续。"', '"林舟昨夜登门。"'),
    ('他说林舟昨夜登门。继续记录。', '"林舟昨夜登门。"'),
    ('"林舟昨夜登门，继续说话。"', '"林舟昨夜登门，"'),
])
def test_boundary_repair_cannot_change_words_punctuation_or_guess(body, quote):
    with pytest.raises(MemoryEvidenceError):
        match_quote(body, quote)


def saved_failed_excerpt(session, w, factory, clock):
    body = second_draft(session, w)
    body.text_content += '\n"林舟昨夜登门。留下委托。"'
    body.payload = {**body.payload, 'body': body.text_content}
    body.content_hash = sha256(body.text_content.encode()).hexdigest()
    from ainovel.services.counting import count_visible_characters
    body.visible_char_count = count_visible_characters(body.text_content)
    draft = session.scalar(select(ChapterDraftRepair).join(WorkflowStep, WorkflowStep.id==ChapterDraftRepair.writing_step_id)
        .where(WorkflowStep.workflow_id==w.id, WorkflowStep.ordinal==2))
    draft.latest_payload = body.payload
    draft.visible_count = body.visible_char_count
    session.commit()
    service, attempt = failed_memory(session, w, factory, clock)
    row = session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.workflow_id == w.id,
        WorkflowArtifact.kind == 'memory_patch_recovery'))
    # Reproduce a valid patch saved by the version before quote-boundary repair.
    from ainovel.agents.memory_first import MemoryPatch
    data = {**row.payload, 'patch': MemoryPatch(changes=[item(quote='"林舟昨夜登门。"')]).model_dump(mode='json')}
    row.payload = data
    row.content_hash = sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    session.commit()
    return service, attempt, data


def test_saved_response_repaired_without_call_or_approval(session, two_ready, session_factory, clock):
    w = two_ready; service, attempt, data = saved_failed_excerpt(session, w, session_factory, clock)
    before = (w.model_calls_used, w.actual_input_tokens, w.actual_output_tokens, attempt.error_detail)
    body_hash = second_draft(session, w).content_hash
    revision = w.revision
    artifact = service.recover_saved(w.id, 2, revision, attempt.id)
    session.expire_all()
    assert w.status == 'PAUSED_AUTHOR_CONFIRMATION' and w.last_error_detail is None
    assert (w.model_calls_used, w.actual_input_tokens, w.actual_output_tokens, attempt.error_detail) == before
    assert attempt.status == 'FAILED' and second_draft(session, w).content_hash == body_hash
    assert not session.query(StoryMemoryEntry).count()
    result = artifact.payload['state_delta']['changes'][0]
    assert {k:v for k,v in result.items() if k!='quote'} == {k:v for k,v in data['patch']['changes'][0].items() if k!='quote'}
    assert result['quote'] == '"林舟昨夜登门。'
    step = session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id == w.id, WorkflowStep.position == w.current_position))
    assert step.kind == 'WRITING' and step.ordinal == 3
    assert step.status == 'PAUSED' and WorkflowService(session).can_resume(w.id)
    event = session.scalar(select(AuditEvent).where(AuditEvent.entity_id == w.id, AuditEvent.action == 'memory_evidence_recovered'))
    assert event and event.actor == 'system' and event.details['source_attempt_id'] == attempt.id
    with pytest.raises(ValueError): service.recover_saved(w.id, 2, revision, attempt.id)


def test_replay_cannot_substitute_facts_or_use_stale_revision(session, two_ready, session_factory, clock):
    w = two_ready; service, attempt, data = saved_failed_excerpt(session, w, session_factory, clock)
    with pytest.raises(ValueError): service.recover_saved(w.id, 2, w.revision-1, attempt.id)
    altered = {'_memory_version':1, 'changes':[{**data['patch']['changes'][0], 'value':'偷偷改写了事实'}]}
    with pytest.raises(ValueError):
        PartialApprovalService(session).confirm_summary(w.id,2,w.revision,data['body_hash'],'',altered,'system',
                                                       _recovery_attempt_id=attempt.id)
    session.expire_all()
    assert w.status == 'PAUSED_ATTEMPTS' and service.recovery(w.id,2)


@pytest.mark.parametrize('recovered', [False, True])
def test_completed_summary_has_executable_resume_without_model_call(client, session, two_ready, session_factory, clock, recovered):
    from test_workflow_web import csrf
    from ainovel.models import ModelAttempt
    w = two_ready
    if recovered:
        service, attempt, _ = saved_failed_excerpt(session, w, session_factory, clock)
        service.recover_saved(w.id, 2, w.revision, attempt.id)
    else:
        PartialApprovalService(session).confirm_summary(w.id, 2, w.revision, second_draft(session, w).content_hash,
            '作者核实的第二章摘要', {}, 'author', confirm_no_changes=True)
    before = (w.model_calls_used, session.query(ModelAttempt).count(), session.query(WorkflowArtifact).count())
    path = f'/workflows/{w.id}'
    page = client.get(path)
    assert page.status_code == 200 and f'action="{path}/resume"' in page.text
    result = client.post(path + '/resume', data={'csrf_token': csrf(client, path)}, follow_redirects=False)
    assert result.status_code == 303
    session.expire_all()
    step = session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id == w.id, WorkflowStep.position == w.current_position))
    assert step.kind == 'WRITING' and step.ordinal == 3 and step.status == 'PENDING'
    assert before == (w.model_calls_used, session.query(ModelAttempt).count(), session.query(WorkflowArtifact).count())
    page = client.get(path)
    assert f'action="{path}/run"' in page.text and '按已确认计划生成正文' in page.text


def test_summary_completion_rolls_back_when_next_step_changed(session, two_ready):
    w = two_ready
    step = session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id == w.id,
        WorkflowStep.position == w.current_position + 1))
    step.status = 'COMPLETED'
    session.commit()
    before = (w.revision, w.current_position, session.query(WorkflowArtifact).count())
    with pytest.raises(ValueError, match='next step changed'):
        PartialApprovalService(session).confirm_summary(w.id, 2, w.revision, second_draft(session, w).content_hash,
            '作者核实的第二章摘要', {}, 'author', confirm_no_changes=True)
    session.expire_all()
    assert before == (w.revision, w.current_position, session.query(WorkflowArtifact).count())
    assert w.status == 'PAUSED_ATTEMPTS' and step.status == 'COMPLETED'
