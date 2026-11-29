from copy import deepcopy

import pytest

from ainovel.agents.correction_contracts import CorrectionProposal
from ainovel.agents.runner import AgentRunner
from ainovel.providers.contracts import ModelRequest
from ainovel.providers.diagnostics import ResponseFailure, safe_failure_detail
from ainovel.providers.fake import FakeProvider
from test_orchestrator import response


def correction():
    return {'corrections': [{
        'summary_id': 'summary-1', 'summary_hash': 'a' * 64,
        'path': '/state_delta/case_status/employer', 'old_value': '旧名',
        'new_value': '新名', 'entity_id': None, 'role': 'employer',
        'evidence': [{'source_type': 'chapter_draft', 'source_id': 'body-1',
                      'source_version': 'b' * 64, 'content_hash': 'b' * 64,
                      'field_path': '/body', 'start': 0, 'end': 2, 'quote': '新名'}],
    }], 'unresolved_reasons': []}


def inputs(state=None):
    return {'chapters': [{'summary': {'id': 'summary-1', 'payload_hash': 'a' * 64,
        'payload': {'summary': '摘要', 'state_delta': state if state is not None else {
            'case_status': {'employer': '旧名'}}}}}]}


def run(payload, source=None):
    request = ModelRequest('fake', '', source or {}, CorrectionProposal.model_json_schema(),
                           16000, 16000, 600, {})
    return AgentRunner().run(FakeProvider([response(payload, 1)]), request, CorrectionProposal)


def test_correction_path_diagnostic_survives_persistence_without_values():
    payload = correction()
    payload['corrections'][0]['path'] = 'sk-private-value'
    with pytest.raises(ResponseFailure) as caught:
        run(payload)
    detail = safe_failure_detail(caught.value)
    assert 'corrections.0.path' in detail
    assert 'JSON Pointer' in detail
    assert 'unknown_field' not in detail
    assert 'sk-private-value' not in detail
    assert '总章数' not in detail


def test_evidence_interval_diagnostic_survives_persistence():
    payload = correction()
    payload['corrections'][0]['evidence'][0]['end'] = 3
    with pytest.raises(ResponseFailure) as caught:
        run(payload)
    detail = safe_failure_detail(caught.value)
    assert 'corrections.0.evidence.0' in detail
    assert '引文' in detail and '位置' in detail
    assert '新名' not in detail


def test_arbitrary_keys_and_values_are_not_exposed_in_correction_diagnostics():
    payload = correction()
    payload['corrections'][0]['sk-private-field'] = 'secret-novel'
    with pytest.raises(ResponseFailure) as caught:
        run(payload)
    detail = safe_failure_detail(caught.value)
    assert 'corrections.0.unknown_field' in detail
    assert 'sk-private-field' not in detail and 'secret-novel' not in detail


def test_unique_dotted_target_is_bound_to_original_summary_without_mutation():
    payload = correction()
    payload['corrections'][0]['path'] = 'state_delta.case_status.employer'
    source = inputs()
    before = deepcopy((payload, source))
    result = run(payload, source)
    assert result.corrections[0].path == '/state_delta/case_status/employer'
    assert result.corrections[0].old_value == '旧名'
    assert (payload, source) == before


@pytest.mark.parametrize('case', ['ambiguous', 'old_value', 'summary_id', 'summary_hash', 'missing', 'body'])
def test_unbound_or_ambiguous_dotted_targets_stay_rejected(case):
    payload = correction()
    change = payload['corrections'][0]
    change['path'] = 'state_delta.case_status.employer'
    source = inputs()
    if case == 'ambiguous':
        source = inputs({'case_status': {'employer': '旧名'}, 'case_status.employer': '另一名'})
    elif case in ('old_value', 'summary_id', 'summary_hash'):
        change[case] = 'wrong'
    elif case == 'missing':
        source = inputs({})
    else:
        change['path'] = 'body.text'
    with pytest.raises(ResponseFailure):
        run(payload, source)


def test_canonical_pointer_with_escaped_key_remains_unchanged():
    payload = correction()
    payload['corrections'][0]['path'] = '/state_delta/a~1b~0c'
    assert run(payload).corrections[0].path == '/state_delta/a~1b~0c'
