"""Task-local correction evidence. Full source documents never enter this pack."""
from copy import deepcopy
import re

from ainovel.services.correction_validation import canonical_role, name_and_qualifier


def leaves(value, path='', depth=0, *, include_lists=True):
    if depth > 24:
        return
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str):
                yield from leaves(item, path + '/' + key.replace('~', '~0').replace('/', '~1'), depth + 1, include_lists=include_lists)
    elif include_lists and isinstance(value, list):
        for index, item in enumerate(value):
            yield from leaves(item, path + '/' + str(index), depth + 1)


def role_mentioned(role, issues):
    # 'state' in 'state_delta' and 'status' in 'case_status' are not field matches.
    return any(re.search(r'(?<![A-Za-z0-9_])' + re.escape(term) + r'(?![A-Za-z0-9_])', issues)
               for term in (role, canonical_role(role)) if term)


def build_correction_context(inputs: dict) -> dict:
    """Select explicit issue targets and small exact clips; never append retry history."""
    issues = [s[:400] for s in inputs.get('issues', [])[:20] if isinstance(s, str)]
    issue_text = '\n'.join(issues)
    quoted = set(re.findall(r'[“「"]([^”」"\n]{1,80})[”」"]', issue_text))
    plan = inputs.get('approved_plan', {})
    chapters = plan.get('payload', {}).get('chapters', [])
    pack = {'format': 'correction_context_v2', 'targets': [], 'evidence': [],
            'issues': issues, 'unresolved_reasons': []}
    for index, chapter in enumerate(inputs.get('chapters', [])[:5]):
        ordinal = chapter.get('ordinal', index + 1)
        if type(ordinal) is not int or not 1 <= ordinal <= len(chapters):
            continue
        body, summary = chapter['body'], chapter['summary']
        for path, old in leaves(summary['payload'].get('state_delta', {}), '/state_delta', include_lists=False):
            role = path.rsplit('/', 1)[-1].replace('~1', '/').replace('~0', '~')
            label = canonical_role(role)
            if not old or not (role_mentioned(role, issue_text) or old in issue_text):
                continue
            if len(old)>120 or len(path)>240:
                pack['unresolved_reasons'].append('目标超出局部姓名字段范围，请先由作者核对。')
                continue
            if len(pack['targets']) >= 20:
                pack['unresolved_reasons'].append('本次问题超过局部处理范围，请分次处理。')
                return pack
            target_id = f't{len(pack["targets"]) + 1}'
            pack['targets'].append({'target_id': target_id, 'ordinal': ordinal,
                'summary_id': summary['id'], 'summary_hash': summary['payload_hash'],
                'path': path, 'old_value': old, 'role': role})
            terms = sorted(quoted | {old, label}, key=lambda word: (-len(word), word))
            sources = [('chapter_draft', body, '/body', body['payload']['body'])]
            sources.extend(('approved_plan', plan, f'/chapters/{ordinal - 1}' + p, text)
                           for p, text in leaves(chapters[ordinal - 1]))
            count = {'chapter_draft': 0, 'approved_plan': 0}
            for kind, source, pointer, text in sources:
                # Keep exact original offsets; overlap is deduplicated, not rewritten.
                windows = []
                for match in re.finditer('|'.join(re.escape(term) for term in terms), text):
                    start, end = max(0, match.start() - 70), min(len(text), match.end() + 70)
                    start = max(start, text.rfind('\n', start, match.start()) + 1)
                    newline = text.find('\n', match.end(), end)
                    if newline != -1:
                        end = newline
                    end = min(end, start + 240)
                    if any(start < right and end > left for left, right in windows):
                        continue
                    windows.append((start, end))
                    if count[kind] >= 3 or len(pack['evidence']) >= 24:
                        break
                    pack['evidence'].append({'evidence_id': f'e{len(pack["evidence"]) + 1}',
                        'target_id': target_id, 'source_type': kind, 'source_id': source['id'],
                        'source_version': source['version'], 'content_hash': source['version'],
                        'field_path': pointer, 'start': start, 'end': end, 'quote': text[start:end]})
                    count[kind] += 1
    if not pack['targets']:
        pack['unresolved_reasons'].append('没有定位到可安全修改的姓名字段，请补充具体修改位置。')
    return pack


def expand_compact_correction(structured: dict, context: dict) -> dict:
    """Resolve model-selected IDs against trusted request data, not model metadata."""
    if context.get('format') != 'correction_context_v2':
        return structured
    changes = structured.get('corrections')
    if isinstance(changes, list) and not any(isinstance(c, dict) and 'target_id' in c for c in changes):
        return structured  # Existing full proposals still undergo authoritative validation.
    from ainovel.agents.correction_contracts import CompactCorrectionProposal
    answer = CompactCorrectionProposal.model_validate(structured)
    targets = {t['target_id']: t for t in context['targets']}
    evidence = {e['evidence_id']: e for e in context['evidence']}
    result = {'corrections': [], 'unresolved_reasons': answer.unresolved_reasons}
    for change in answer.corrections:
        target = targets.get(change.target_id)
        if target is None:
            raise ValueError('unknown correction target')
        refs = []
        for identifier in change.evidence_ids:
            ref = evidence.get(identifier)
            if ref is None or ref['target_id'] != change.target_id:
                raise ValueError('unknown or unrelated correction evidence')
            refs.append({key: deepcopy(value) for key, value in ref.items()
                         if key not in {'evidence_id', 'target_id'}})
        result['corrections'].append({key: target[key] for key in
            ('summary_id', 'summary_hash', 'path', 'old_value', 'role')} |
            {'new_value': change.new_value, 'entity_id': None, 'evidence': refs})
    return result


def local_evidence_proposal(inputs: dict):
    """A candidate is not authority: the service decides proof vs author review."""
    from ainovel.agents.correction_contracts import CorrectionProposal
    pack = build_correction_context(inputs)
    issue_text = '\n'.join(pack['issues'])
    names = set(re.findall(r'[“「"]([^”」"\n]{1,80})[”」"]', issue_text))
    changes = []
    for target in pack['targets']:
        if not role_mentioned(target['role'], issue_text):
            return None
        refs = [e for e in pack['evidence'] if e['target_id'] == target['target_id']]
        try:
            old_name,qualifier=name_and_qualifier(target['old_value'])
        except ValueError:
            return None
        label = re.escape(canonical_role(target['role']))
        labelled = set(re.findall(label + r'\s*[:：]\s*([^\s，。；,.;\n]+)', '\n'.join(e['quote'] for e in refs)))
        candidates = [name for name in names | labelled if name not in {old_name,target['old_value']} and
                      all(any(e['source_type'] == kind and name in e['quote'] for e in refs)
                          for kind in ('chapter_draft', 'approved_plan'))]
        if len(candidates) != 1:
            return None
        name = candidates[0]
        ids = [next(e['evidence_id'] for e in refs if e['source_type'] == kind and name in e['quote'])
               for kind in ('chapter_draft', 'approved_plan')]
        changes.append({'target_id': target['target_id'], 'new_value': name+qualifier, 'evidence_ids': ids})
    if not changes or pack['unresolved_reasons']:
        return None
    return CorrectionProposal.model_validate(expand_compact_correction(
        {'corrections': changes, 'unresolved_reasons': []}, pack))
