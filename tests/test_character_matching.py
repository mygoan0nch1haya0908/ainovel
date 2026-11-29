from uuid import uuid4
from test_auto_correction_service import failed_review
from test_partial_approval_service import two_ready
from test_orchestrator import ready_project, session_factory, clock
from ainovel.models import CharacterEntity, CharacterObservationRecord
from ainovel.services.automatic_correction import AutomaticCorrectionService


def add_card(session, w, body, summary):
    entity = CharacterEntity(id=str(uuid4()), project_id=w.project_id, name='新名')
    session.add(entity)
    session.flush()
    row = CharacterObservationRecord(id=str(uuid4()), project_id=w.project_id,
        workflow_id=w.id, body_id=body.id, body_hash=body.content_hash, summary_id=summary.id,
        ordinal=1, observation_key='known-person', name='新名', identity='',
        evidence=[], point_ids=[], entity_id=entity.id, status='CANDIDATE')
    session.add(row)
    session.commit()
    return row


def test_local_match_requires_card_and_dual_source_evidence(session, failed_review):
    from ainovel.services.character_matching import local_name_proposal
    w, seg, body, summary, plan = failed_review
    service = AutomaticCorrectionService(session)
    cycle = service.authorize(w.id, w.revision, 'author')
    assert local_name_proposal(session, cycle.id) is None
    add_card(session, w, body, summary)
    proposal = local_name_proposal(session, cycle.id)
    assert proposal is not None
    assert proposal.corrections[0].new_value == '新名'
    assert service.validate(cycle.id, proposal) == []


def test_stale_or_ambiguous_cards_never_authorize_local_fix(session, failed_review):
    from ainovel.services.character_matching import local_name_proposal
    w, seg, body, summary, plan = failed_review
    row = add_card(session, w, body, summary)
    cycle = AutomaticCorrectionService(session).authorize(w.id, w.revision, 'author')
    row.body_hash = '0' * 64
    session.commit()
    assert local_name_proposal(session, cycle.id) is None


def test_same_name_distinct_identities_require_author(session, failed_review):
    from ainovel.services.character_matching import local_name_proposal
    w, seg, body, summary, plan = failed_review
    add_card(session, w, body, summary)
    session.add(CharacterEntity(id=str(uuid4()), project_id=w.project_id, name='新名'))
    session.commit()
    cycle = AutomaticCorrectionService(session).authorize(w.id, w.revision, 'author')
    assert local_name_proposal(session, cycle.id) is None


def test_english_role_uses_only_fixed_label_mapping(session, failed_review):
    from ainovel.services.character_matching import local_name_proposal
    from ainovel.services.partial_approval import PartialApprovalService
    w, seg, body, summary, plan = failed_review
    summary.payload = {**summary.payload, 'state_delta': {'employer': '旧名'}}
    seg.artifact_manifest = PartialApprovalService(session)._manifest(w, 1, 1)
    session.commit()
    add_card(session, w, body, summary)
    service = AutomaticCorrectionService(session)
    cycle = service.authorize(w.id, w.revision, 'author')
    proposal = local_name_proposal(session, cycle.id)
    assert proposal is not None
    assert proposal.corrections[0].path == '/state_delta/employer'
    assert service.validate(cycle.id, proposal) == []
