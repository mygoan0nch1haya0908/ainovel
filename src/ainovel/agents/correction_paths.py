"""Normalize spelling of a uniquely bound target, never infer a correction."""
from copy import deepcopy


def _targets(state):
    pending = [(state, ('state_delta',))]
    leaves = []
    visited = 0
    while pending:
        value, parts = pending.pop()
        visited += 1
        if visited > 4096 or len(parts) > 32:
            return []  # Fail closed: an incomplete scan cannot prove uniqueness.
        if isinstance(value, str):
            pointer = '/' + '/'.join(p.replace('~', '~0').replace('/', '~1') for p in parts)
            leaves.append(('.'.join(parts), pointer, value))
        elif isinstance(value, dict):
            pending.extend((v, (*parts, k)) for k, v in value.items() if isinstance(k, str))
        elif isinstance(value, list):
            pending.extend((v, (*parts, str(i))) for i, v in enumerate(value))
    return leaves


def normalize_correction_paths(structured: dict, inputs: dict) -> dict:
    """Accept dotted targets only when ID, hash, old value and path are unambiguous.

    Canonical pointers still go through the existing schema and source/evidence
    validation. This helper neither applies edits nor repairs evidence offsets.
    """
    changes = structured.get('corrections')
    chapters = inputs.get('chapters')
    if not isinstance(changes, list) or not isinstance(chapters, list) or len(changes) > 20:
        return structured
    result = deepcopy(structured)
    for change in result['corrections']:
        if not isinstance(change, dict):
            continue
        path = change.get('path')
        if not isinstance(path, str) or not path.startswith('state_delta.'):
            continue
        sources = [chapter['summary'] for chapter in chapters
                   if isinstance(chapter, dict) and isinstance(chapter.get('summary'), dict)
                   and chapter['summary'].get('id') == change.get('summary_id')]
        if len(sources) != 1 or sources[0].get('payload_hash') != change.get('summary_hash'):
            continue
        payload = sources[0].get('payload')
        if not isinstance(payload, dict):
            continue
        matches = [(pointer, old) for alias, pointer, old in _targets(payload.get('state_delta'))
                   if alias == path]
        if len(matches) == 1 and matches[0][1] == change.get('old_value'):
            change['path'] = matches[0][0]
    return result
