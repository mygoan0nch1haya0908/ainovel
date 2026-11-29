"""Small, provenance-bound character hints; never fuzzy-merge identities."""
from hashlib import sha256
import re
from sqlalchemy import select
from ainovel.models import CharacterEntity, CharacterObservationRecord, WorkflowArtifact, GenerationWorkflow, CorrectionCycle
from ainovel.services.character_memory import CharacterMemoryService
from ainovel.services.correction_validation import canonical_role


def matching_context(session, workflow_id, ordinal):
    w = session.get(GenerationWorkflow, workflow_id)
    if w is None:
        return []
    service = CharacterMemoryService(session)
    scope = set(service.point_scope(workflow_id, ordinal, include_dependencies=True))
    rows = session.scalars(select(CharacterObservationRecord).where(
        CharacterObservationRecord.project_id == w.project_id,
        CharacterObservationRecord.workflow_id == workflow_id,
        CharacterObservationRecord.ordinal <= ordinal,
        CharacterObservationRecord.status.in_(('CANDIDATE', 'OFFICIAL'))
    ).order_by(CharacterObservationRecord.ordinal.desc(), CharacterObservationRecord.id))
    result = []
    for row in rows:
        if row.point_ids and not scope.intersection(row.point_ids):
            continue
        if not row.point_ids and row.ordinal < ordinal - 1:
            continue
        body = session.get(WorkflowArtifact, row.body_id)
        summary = session.get(WorkflowArtifact, row.summary_id)
        if not service._active(body) or not service._active(summary):
            continue
        if sha256(body.payload['body'].encode()).hexdigest() != row.body_hash or body.content_hash != row.body_hash:
            continue
        entity = session.get(CharacterEntity, row.entity_id) if row.entity_id else None
        if entity and (entity.project_id != w.project_id or entity.name != row.name):
            continue
        if len(row.name) > 200 or len(row.identity) > 400:
            continue
        result.append({'record_id': row.id, 'entity_id': entity.id if entity else None,
            'name': row.name, 'identity': row.identity, 'body_id': row.body_id,
            'body_hash': row.body_hash, 'trust': row.status.lower()})
        if len(result) == 30:
            break
    return result


def _leaves(value, path=''):
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _leaves(item, path + '/' + str(key).replace('~', '~0').replace('/', '~1'))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _leaves(item, path + '/' + str(index))


def local_name_proposal(session, cycle_id):
    from ainovel.agents.correction_contracts import CorrectionProposal
    from ainovel.services.automatic_correction import AutomaticCorrectionService
    cycle = session.get(CorrectionCycle, cycle_id)
    if cycle is None:
        return None
    service = AutomaticCorrectionService(session)
    try:
        _, plan, _ = service._current(cycle)
    except ValueError:
        return None
    review = session.get(WorkflowArtifact, cycle.bindings['review_id'])
    issues = '\n'.join(review.payload['issues'])
    changes = []
    for entry in cycle.bindings['manifest']['chapters']:
        body = session.get(WorkflowArtifact, entry['body_id'])
        summary = session.get(WorkflowArtifact, entry['summary_id'])
        cards = matching_context(session, cycle.workflow_id, entry['ordinal'])
        chapter = plan.payload['chapters'][entry['ordinal'] - 1]
        for path, old in _leaves(summary.payload.get('state_delta', {}), '/state_delta'):
            role = path.split('/')[-1].replace('~1', '/').replace('~0', '~')
            label = canonical_role(role)
            if not old or not any(word in issues for word in (role, label, old)):
                continue
            matches = re.findall(re.escape(label) + r'\s*[:：]\s*([^\s，。；,.;\n]+)', body.payload['body'])
            if len(matches) != 1 or matches[0] == old:
                continue
            name = matches[0]
            identities = {card['entity_id'] for card in cards if card['name'] == name}
            if len(identities) != 1 or None in identities:
                continue
            project_id = session.get(GenerationWorkflow, cycle.workflow_id).project_id
            entities = session.scalars(select(CharacterEntity.id).where(
                CharacterEntity.project_id == project_id, CharacterEntity.name == name)).all()
            if len(entities) != 1:
                continue
            evidence = []
            sources = [('chapter_draft', body, '/body', body.payload['body'])]
            sources.extend(('approved_plan', plan, f"/chapters/{entry['ordinal']-1}" + p, text)
                           for p, text in _leaves(chapter))
            for kind, source, pointer, text in sources:
                match = re.search(re.escape(label) + r'\s*[:：]\s*' + re.escape(name) + r'(?=$|[\s，。；,.;\n])', text)
                if match and not any(ref['source_type'] == kind for ref in evidence):
                    evidence.append({'source_type': kind, 'source_id': source.id,
                        'source_version': source.content_hash, 'content_hash': source.content_hash,
                        'field_path': pointer, 'start': match.start(), 'end': match.end(), 'quote': match.group()})
            if len(evidence) == 2:
                changes.append({'summary_id': summary.id, 'summary_hash': entry['summary_hash'],
                    'path': path, 'old_value': old, 'new_value': name, 'role': role,
                    'entity_id': None, 'evidence': evidence})
    if not changes or len(changes) > 20:
        return None
    proposal = CorrectionProposal(corrections=changes, unresolved_reasons=[])
    return None if service.validate(cycle.id, proposal) else proposal
