from test_auto_correction_service import failed_review
from test_partial_approval_service import two_ready
from test_orchestrator import ready_project, session_factory, clock, make_orchestrator, response
from ainovel.providers.fake import FakeProvider
from ainovel.services.automatic_correction import AutomaticCorrectionService


def explicit_issue(session, w):
    from sqlalchemy import select
    from ainovel.models import WorkflowStep, WorkflowArtifact
    step = session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id == w.id,
        WorkflowStep.position == w.current_position))
    review = session.get(WorkflowArtifact, step.active_artifact_id)
    review.payload = {'passed': False, 'issues': ['雇主字段“旧名”应统一为“新名”。'], 'evidence_queries': []}
    session.commit()


def narrative_sources(session, fixture):
    from copy import deepcopy
    from hashlib import sha256
    from ainovel.services.partial_approval import PartialApprovalService
    from ainovel.services.counting import count_visible_characters
    from ainovel.services.author_revisions import fingerprint
    w, seg, body, summary, plan = fixture
    body.payload = {**body.payload, 'body': body.payload['body'].replace('雇主：新名。', '新名带着委托书登门。')}
    body.text_content = body.payload['body']; body.content_hash = sha256(body.text_content.encode()).hexdigest()
    body.visible_char_count = count_visible_characters(body.text_content)
    payload = deepcopy(plan.payload); payload['chapters'][0]['goal'] = '新名带来委托，主角接受案件。'
    plan.payload = payload
    plan.content_hash = fingerprint(dict(kind=plan.kind, ordinal=plan.ordinal, text_content=plan.text_content,
        payload=plan.payload, visible_char_count=plan.visible_char_count))
    seg.plan_hash = plan.content_hash
    seg.artifact_manifest = {**seg.artifact_manifest, **PartialApprovalService(session)._manifest(w, 1, 1)}
    explicit_issue(session, w)


def test_precise_dual_source_name_fix_prepares_locally_without_card_or_call(session, failed_review):
    from ainovel.models import ModelAttempt
    w, seg, body, summary, plan = failed_review
    explicit_issue(session, w)
    count = session.query(ModelAttempt).count()
    service = AutomaticCorrectionService(session)
    cycle = service.authorize(w.id, w.revision, 'author')
    service.start(cycle.id, cycle.revision, 'author')
    assert cycle.status == 'APPLY' and cycle.proposal['corrections'][0]['new_value'] == '新名'
    assert cycle.proposal_reserved is False and session.query(ModelAttempt).count() == count
    assert not cycle.bindings.get('requires_identity_confirmation')


def test_narrative_patch_needs_explicit_identity_confirmation_even_on_continue(session, failed_review):
    import pytest
    from ainovel.models import WorkflowStep
    narrative_sources(session, failed_review)
    w, seg, body, summary, plan = failed_review
    service = AutomaticCorrectionService(session)
    cycle = service.authorize(w.id, w.revision, 'author')
    service.start(cycle.id, cycle.revision, 'author')
    assert cycle.status == 'APPLY' and not cycle.applied
    assert cycle.bindings.get('requires_identity_confirmation') is True
    with pytest.raises(ValueError):
        service.apply_and_recheck(cycle.id, w.revision, 'author')
    session.expire_all()
    assert not cycle.applied
    old_body, old_plan = dict(body.payload), dict(plan.payload)
    service.apply_and_recheck(cycle.id, w.revision, 'author', identity_confirmed=True)
    session.expire_all()
    assert cycle.applied and cycle.recheck_reserved
    assert body.payload == old_body and plan.payload == old_plan
    assert summary.payload['state_delta']['雇主'] == '旧名'
    assert session.get(WorkflowStep, summary.step_id).active_artifact_id != summary.id


def test_actual_proposal_request_is_compact_and_preserves_candidate_schema(session, failed_review, session_factory, clock):
    w, seg, body, summary, plan = failed_review
    service = AutomaticCorrectionService(session)
    cycle = service.authorize(w.id, w.revision, 'author')
    service.start(cycle.id, cycle.revision, 'author')
    provider = FakeProvider([response({'corrections': [], 'unresolved_reasons': ['作者判断']}, 99)])
    make_orchestrator(session_factory, provider, clock).run_until_blocked(w.id)
    request = provider.requests[0]
    assert request.input_payload.get('format') == 'correction_context_v2'
    assert 'chapters' not in request.input_payload and 'approved_plan' not in request.input_payload
    assert body.payload['body'] not in str(request.input_payload)
    assert 'CompactNameCorrection' in request.output_schema.get('$defs', {})
    assert request.max_output_tokens == 16000 and request.timeout_seconds == 600


def test_no_target_pauses_before_any_paid_request(session, failed_review, session_factory, clock):
    from ainovel.models import WorkflowArtifact
    w, *_ = failed_review
    service = AutomaticCorrectionService(session)
    cycle = service.authorize(w.id, w.revision, 'author')
    review = session.get(WorkflowArtifact, cycle.bindings['review_id'])
    review.payload = {**review.payload, 'issues': ['请检查叙述是否自然']}
    # Bind a fresh authorized snapshot to the fixture's changed review.
    from ainovel.services.partial_approval import fingerprint
    cycle.bindings = {**cycle.bindings, 'review_hash': fingerprint(review.payload)}
    session.commit()
    service.start(cycle.id, cycle.revision, 'author')
    provider = FakeProvider([])
    make_orchestrator(session_factory, provider, clock).run_until_blocked(w.id)
    session.expire_all()
    assert cycle.status == 'AUTHOR' and not cycle.proposal_reserved and cycle.reasons
    assert provider.requests == [] and w.status == 'PAUSED_AUTHOR_CONFIRMATION'


def test_duplicate_character_names_require_author_even_with_role_labels(session, failed_review):
    from uuid import uuid4
    from ainovel.models import CharacterEntity
    w, *_ = failed_review
    explicit_issue(session, w)
    session.add_all([CharacterEntity(id=str(uuid4()), project_id=w.project_id, name='新名') for _ in range(2)])
    session.commit()
    service = AutomaticCorrectionService(session)
    cycle = service.authorize(w.id, w.revision, 'author')
    service.start(cycle.id, cycle.revision, 'author')
    assert cycle.status == 'APPLY' and not cycle.applied
    assert cycle.bindings.get('requires_identity_confirmation')


def test_source_change_after_narrative_preview_cannot_be_confirmed(session, failed_review):
    import pytest
    narrative_sources(session, failed_review)
    w, seg, body, summary, plan = failed_review
    service = AutomaticCorrectionService(session)
    cycle = service.authorize(w.id, w.revision, 'author')
    service.start(cycle.id, cycle.revision, 'author')
    summary.payload = {**summary.payload, 'state_delta': {'雇主': '已被作者修改'}}
    session.commit()
    with pytest.raises(ValueError):
        service.apply_and_recheck(cycle.id, w.revision, 'author', identity_confirmed=True)
    session.expire_all()
    assert not cycle.applied and not cycle.bindings.get('identity_confirmation')
    assert summary.payload['state_delta']['雇主'] == '已被作者修改'


def test_author_checkbox_cannot_excuse_conflicting_role_outside_clipped_evidence(session, failed_review):
    from copy import deepcopy
    from hashlib import sha256
    from ainovel.services.counting import count_visible_characters
    from ainovel.services.correction_context import build_correction_context, expand_compact_correction
    from ainovel.agents.correction_contracts import CorrectionProposal
    from ainovel.services.author_revisions import fingerprint
    from ainovel.services.partial_approval import PartialApprovalService
    narrative_sources(session, failed_review)
    w, seg, body, summary, plan = failed_review
    body.payload = {**body.payload, 'body': body.payload['body'] + '\n雇主：另一人物。'}
    body.text_content=body.payload['body'];body.content_hash=sha256(body.text_content.encode()).hexdigest()
    body.visible_char_count=count_visible_characters(body.text_content)
    payload = deepcopy(plan.payload); payload['chapters'][0]['ending_hook'] = '雇主：另一人物。'
    plan.payload = payload
    plan.content_hash=fingerprint(dict(kind=plan.kind, ordinal=plan.ordinal, text_content=plan.text_content,
        payload=plan.payload, visible_char_count=plan.visible_char_count));seg.plan_hash=plan.content_hash
    seg.artifact_manifest = {**seg.artifact_manifest, **PartialApprovalService(session)._manifest(w, 1, 1)}
    session.commit()
    service = AutomaticCorrectionService(session)
    cycle = service.authorize(w.id, w.revision, 'author')
    pack=build_correction_context(service._source_input(cycle))
    ids=[next(e['evidence_id'] for e in pack['evidence'] if e['source_type']==kind and '新名' in e['quote'])
         for kind in ('chapter_draft','approved_plan')]
    proposal=CorrectionProposal.model_validate(expand_compact_correction({'corrections':[
        {'target_id':'t1','new_value':'新名','evidence_ids':ids}],'unresolved_reasons':[]},pack))
    assert service.validate(cycle.id, proposal, allow_narrative=True)


def test_local_name_patch_keeps_existing_identity_qualifier(session, failed_review):
    from ainovel.services.partial_approval import PartialApprovalService
    from ainovel.agents.correction_contracts import CorrectionProposal
    narrative_sources(session, failed_review)
    w, seg, body, summary, plan = failed_review
    summary.payload={**summary.payload,'state_delta':{'雇主':'旧名（工程师，自称）'}}
    seg.artifact_manifest={**seg.artifact_manifest,**PartialApprovalService(session)._manifest(w,1,1)}
    session.commit()
    service=AutomaticCorrectionService(session)
    cycle=service.authorize(w.id,w.revision,'author');service.start(cycle.id,cycle.revision,'author')
    assert cycle.status=='APPLY' and cycle.bindings.get('requires_identity_confirmation')
    assert cycle.proposal['corrections'][0]['new_value']=='新名（工程师，自称）'
    proposal=CorrectionProposal.model_validate(cycle.proposal)
    proposal.corrections[0].new_value='新名'
    assert service.validate(cycle.id,proposal,allow_narrative=True)
    service.apply_and_recheck(cycle.id,w.revision,'author',identity_confirmed=True)
    from ainovel.models import WorkflowStep,WorkflowArtifact
    active=session.get(WorkflowArtifact,session.get(WorkflowStep,summary.step_id).active_artifact_id)
    assert active.payload['state_delta']['雇主']=='新名（工程师，自称）'
