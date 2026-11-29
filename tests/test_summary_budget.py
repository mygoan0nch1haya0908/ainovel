from copy import deepcopy
from datetime import datetime, timezone, timedelta

import pytest
from sqlalchemy import select
from test_orchestrator import ready_project, session_factory, clock, make_orchestrator, response
from test_partial_approval_service import two_ready, second_draft
from test_model_profiles import MemoryVault
from ainovel.models import WorkflowPromptSnapshot, WorkflowStep, WorkflowArtifact, ModelAttempt, AuditEvent, ProjectLLMClaim, PlanDecision
from ainovel.providers.fake import FakeProvider
from ainovel.services.model_profiles import ModelProfileService, ProfileInput


def legacy_summary(session, w, characters=True, *, context_limit=1000000, output_limit=32000):
    from ainovel.services.character_memory import CharacterMemoryService
    w.summarizer_output_tokens = 4000
    original = session.scalar(select(WorkflowPromptSnapshot).where(
        WorkflowPromptSnapshot.workflow_id == w.id, WorkflowPromptSnapshot.role == 'chapter_summarizer'))
    original.parameters = {**original.parameters, 'max_output_tokens': 4000}
    profile = ModelProfileService(session, vault=MemoryVault()).create(
        ProfileInput('summary test', 'https://example.com/v1', 'remote', w.model_name, context_limit, output_limit), api_key='fake')
    w.model_profile_version_id = profile.version_id
    w.provider_name = 'compatible'
    session.commit()
    if characters: CharacterMemoryService(session).enable(w.id, w.revision, 'author')
    return original


def test_new_summary_defaults_and_snapshots_have_separate_capacity(session, ready_project):
    from ainovel.chapter_test import CHAPTER_TEST_BUDGETS
    from ainovel.services.workflows import DEFAULT_BUDGETS, WorkflowService
    assert DEFAULT_BUDGETS.summarizer_output == CHAPTER_TEST_BUDGETS.summarizer_output == 16000
    w = WorkflowService(session).start(ready_project.id, 'fake', 'demo', 1, CHAPTER_TEST_BUDGETS)
    snap = session.scalar(select(WorkflowPromptSnapshot).where(WorkflowPromptSnapshot.workflow_id == w.id,
        WorkflowPromptSnapshot.role == 'chapter_summarizer'))
    assert snap.parameters['max_output_tokens'] == w.summarizer_output_tokens == 16000


@pytest.mark.parametrize('characters', [False, True])
def test_update_keeps_pause_content_counts_and_reaches_next_summary_request(session, two_ready, session_factory, clock, characters):
    from ainovel.services.summary_budget import update_summary_output
    from ainovel.services.chapter_retry import authorize_chapter_retry
    w = two_ready; legacy_summary(session, w, characters)
    body = second_draft(session, w); old_body = deepcopy(body.payload)
    before = (w.status, w.current_position, w.model_calls_used, w.actual_input_tokens, w.actual_output_tokens,
              w.total_input_token_limit, w.total_output_token_limit, session.query(ModelAttempt).count(), session.query(WorkflowArtifact).count())
    snapshots = list(session.scalars(select(WorkflowPromptSnapshot).where(WorkflowPromptSnapshot.workflow_id == w.id)))
    old_schemas = {s.id:deepcopy(s.output_schema) for s in snapshots}
    others = {s.id:deepcopy(s.parameters) for s in snapshots if not s.role.startswith('chapter_summarizer')}
    update_summary_output(session, w.id, w.revision, 1200, 'author')
    assert before == (w.status, w.current_position, w.model_calls_used, w.actual_input_tokens, w.actual_output_tokens,
        w.total_input_token_limit, w.total_output_token_limit, session.query(ModelAttempt).count(), session.query(WorkflowArtifact).count())
    assert w.summarizer_output_tokens == 1200
    for snap in snapshots:
        assert snap.output_schema == old_schemas[snap.id]
        if snap.role.startswith('chapter_summarizer'): assert snap.parameters['max_output_tokens'] == 1200
        else: assert snap.parameters == others[snap.id]
    assert session.scalar(select(AuditEvent).where(AuditEvent.action == 'summary_output_budget_updated'))
    authorize_chapter_retry(session, w.id, w.revision, 'author', continue_generation=True)
    payload = {'summary':'第二章简要摘要', 'state_delta':{}}
    if characters: payload['character_observations'] = []
    provider = FakeProvider([response(payload, 99)])
    from types import SimpleNamespace
    orchestrator = make_orchestrator(session_factory, provider, clock)
    orchestrator._provider_resolver = SimpleNamespace(resolve=lambda *args, **kwargs: provider)
    orchestrator.advance(w.id)
    request = provider.requests[0]
    assert request.max_output_tokens == 1200
    assert '只记录本章实际发生的变化' in request.system_prompt
    assert '1200 tokens 内结束' not in request.system_prompt
    session.expire_all()
    assert body.payload == old_body
    step = session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id == w.id, WorkflowStep.position == w.current_position))
    assert (step.kind, step.ordinal) == ('WRITING', 3)


@pytest.mark.parametrize('case', ['stale','running','claim','lease','capacity','context','budget','calls','missing_snapshot','bad_value'])
def test_update_refuses_unsafe_state_atomically(session, two_ready, case):
    from ainovel.services.summary_budget import update_summary_output
    w = two_ready
    original = legacy_summary(session, w, context_limit=18000 if case == 'context' else 1000000,
                              output_limit=1000 if case == 'capacity' else 4000 if case == 'context' else 32000)
    revision = w.revision; limit = 1200
    step = session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id == w.id, WorkflowStep.position == w.current_position))
    if case == 'stale': revision -= 1
    if case == 'running': w.status = 'GENERATING_CHAPTERS'
    if case == 'claim': session.add(ProjectLLMClaim(project_id=w.project_id, owner_id='busy'))
    if case == 'lease': step.lease_owner='busy';step.lease_expires_at=datetime.now(timezone.utc)+timedelta(seconds=10)
    if case == 'budget': w.total_output_token_limit=w.actual_output_tokens+1199
    if case == 'calls': w.model_call_limit=w.model_calls_used
    if case == 'missing_snapshot': session.delete(original)
    if case == 'bad_value': limit=True
    session.commit()
    with pytest.raises(ValueError): update_summary_output(session,w.id,revision,limit,'author')
    session.expire_all()
    assert w.summarizer_output_tokens==4000
    assert not session.scalar(select(AuditEvent).where(AuditEvent.action=='summary_output_budget_updated'))


def test_compact_policy_does_not_change_other_step_prompts():
    from ainovel.agents.summary_policy import summary_prompt
    for kind in ('WRITING','PLANNING','REVIEWING','CORRECTING','EXTRACTING_CHARACTERS'):
        assert summary_prompt('existing',kind)=='existing'


def test_compact_character_guidance_preserves_exact_evidence_contract():
    from ainovel.agents.summary_policy import summary_prompt
    prompt = summary_prompt('existing', 'SUMMARIZING')
    assert 'identity 必须逐字摘录' in prompt
    assert '姓名是身份' in prompt and '姓名：身份' in prompt
    assert 'identity 留空字符串' in prompt
    assert '相关关键事实仍保留在 summary 或 state_delta' in prompt


def test_plain_summary_skips_instructions_for_fields_outside_its_schema():
    from ainovel.agents.contracts import ChapterSummaryDelta
    from ainovel.agents.summary_policy import summary_prompt

    prompt = summary_prompt('existing', 'SUMMARIZING', schema=ChapterSummaryDelta.model_json_schema())
    assert '只记录本章实际发生的变化' in prompt
    assert 'character_observations' not in prompt
    assert '来源标识与哈希' not in prompt


def test_compact_exact_identity_remains_valid_for_character_memory(session, two_ready):
    from hashlib import sha256
    from test_character_candidates import summary_with_people
    from ainovel.services.character_memory import CharacterMemoryService
    summary, body = summary_with_people(session, two_ready)
    quote = '林舟是守备军第三营的副指挥官。'
    body.payload = {**body.payload, 'body': quote + body.payload['body']}
    body.content_hash = sha256(body.payload['body'].encode()).hexdigest()
    person = deepcopy(summary.payload['character_observations'][0])
    person.update(name='林舟', identity='守备军第三营的副指挥官')
    person['evidence'][0].update(source_version=body.content_hash, content_hash=body.content_hash,
                                start=0, end=len(quote), quote=quote)
    summary.payload = {**summary.payload, 'character_observations':[person]}
    session.commit()
    rows = CharacterMemoryService(session).register(summary.id)
    assert len(rows) == 1 and rows[0].identity == person['identity']


@pytest.mark.parametrize('characters', [False, True])
def test_scoped_summary_request_uses_same_compact_policy_and_budget(session, ready_project, characters):
    from uuid import uuid4
    from hashlib import sha256
    from test_scoped_context_selection import scoped_fixture
    from test_orchestrator import plan_payload
    from test_draft_repair import body_with_evidence
    from ainovel.services.scoped_context import ScopedContextService
    from ainovel.services.character_memory import CharacterMemoryService
    w, planner, card, _ = scoped_fixture(session, ready_project)
    plan = WorkflowArtifact(id=str(uuid4()), workflow_id=w.id, step_id=planner.id, kind='batch_plan',
        payload=plan_payload(3), text_content='', content_hash='a'*64)
    writer = WorkflowStep(id=str(uuid4()), workflow_id=w.id, kind='WRITING', ordinal=1, position=1, status='COMPLETED')
    summary = WorkflowStep(id=str(uuid4()), workflow_id=w.id, kind='SUMMARIZING', ordinal=1, position=2, status='PENDING')
    text = body_with_evidence(5200)
    body = WorkflowArtifact(id=str(uuid4()), workflow_id=w.id, step_id=writer.id, kind='chapter_draft', ordinal=1,
        payload={'title':'第一章','body':text}, text_content=text, visible_char_count=5200, content_hash=sha256(text.encode()).hexdigest())
    session.add_all([writer,summary]);session.flush()
    session.add_all([plan,body]);session.flush()
    planner.active_artifact_id=plan.id;planner.status='COMPLETED';writer.active_artifact_id=body.id
    session.add(PlanDecision(id=str(uuid4()), workflow_id=w.id, decision='approved', reason='', actor='author'))
    w.current_position=2;w.status='GENERATING_CHAPTERS'
    if characters: CharacterMemoryService(session).install_snapshot(w.id)
    session.commit()
    request = ScopedContextService(session).build_request(w.id,summary.id,card_id=card.id)
    assert 1200 < request.max_output_tokens <= w.summarizer_output_tokens
    assert '只记录本章实际发生的变化' in request.system_prompt
    assert ('character_observations' in request.output_schema['properties']) is characters
    assert w.model_calls_used==0
