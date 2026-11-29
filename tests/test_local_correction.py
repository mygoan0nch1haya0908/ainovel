from copy import deepcopy
import json

import pytest


def source_input():
    return {'chapters': [{'ordinal': 1,
        'body': {'id': 'body1', 'version': 'a' * 64, 'payload': {'body': '无关背景' * 200 + '\n雇主：新名。\n' + '无关尾声' * 200}},
        'summary': {'id': 'summary1', 'payload_hash': 'b' * 64,
                    'payload': {'summary': '无关摘要', 'state_delta': {'employer': '旧名', '地点': '远方'}}}}],
        'approved_plan': {'id': 'plan1', 'version': 'c' * 64,
            'payload': {'chapters': [{'goal': '雇主：新名。', 'ending_hook': '无关计划' * 200},
                                     {'goal': '另一章不得注入'}]}},
        'issues': ['employer 记为“旧名”，应为“新名”。'],
        'previous_attempts': ['DEBUG_SENTINEL']}


def test_pack_only_contains_target_and_bounded_exact_source_clips():
    from ainovel.services.correction_context import build_correction_context
    original = source_input(); before = deepcopy(original)
    pack = build_correction_context(original)
    encoded = json.dumps(pack, ensure_ascii=False)
    assert '另一章不得注入' not in encoded and 'DEBUG_SENTINEL' not in encoded
    assert '无关摘要' not in encoded and '无关计划' not in encoded
    assert len(encoded) < 4000
    assert len(pack['targets']) == 1 and pack['targets'][0]['path'] == '/state_delta/employer'
    assert {e['source_type'] for e in pack['evidence']} == {'chapter_draft', 'approved_plan'}
    body = original['chapters'][0]['body']['payload']['body']
    for item in pack['evidence']:
        text = body if item['source_type'] == 'chapter_draft' else '雇主：新名。'
        assert text[item['start']:item['end']] == item['quote']
        assert len(item['quote']) <= 240
    assert original == before


def test_compact_answer_expands_only_server_bound_references():
    from ainovel.services.correction_context import build_correction_context, expand_compact_correction
    from ainovel.agents.correction_contracts import CorrectionProposal
    pack = build_correction_context(source_input())
    answer = {'corrections': [{'target_id': pack['targets'][0]['target_id'], 'new_value': '新名',
                             'evidence_ids': [e['evidence_id'] for e in pack['evidence']]}], 'unresolved_reasons': []}
    parsed = CorrectionProposal.model_validate(expand_compact_correction(answer, pack))
    change = parsed.corrections[0]
    assert (change.summary_id, change.path, change.old_value, change.new_value) == ('summary1', '/state_delta/employer', '旧名', '新名')
    assert change.evidence[0].source_id == 'body1'
    answer['corrections'][0]['evidence_ids'][0] = 'forged'
    with pytest.raises(ValueError):
        expand_compact_correction(answer, pack)


def test_unlocatable_issue_has_no_blind_full_context_fallback():
    from ainovel.services.correction_context import build_correction_context
    inputs = source_input(); inputs['issues'] = ['请检查叙述是否自然']
    pack = build_correction_context(inputs)
    assert pack['targets'] == [] and pack['evidence'] == []
    assert pack['unresolved_reasons']


def test_legacy_proposal_not_changed_by_compact_adapter():
    from ainovel.services.correction_context import expand_compact_correction, build_correction_context
    legacy = {'corrections': [], 'unresolved_reasons': ['需要作者决定']}
    assert expand_compact_correction(legacy, build_correction_context(source_input())) == legacy


def test_many_body_mentions_do_not_starve_plan_evidence():
    from ainovel.services.correction_context import build_correction_context
    inputs = source_input()
    inputs['chapters'][0]['body']['payload']['body'] = ('雇主：新名。\n' + '背景' * 180 + '\n') * 12
    pack = build_correction_context(inputs)
    assert {e['source_type'] for e in pack['evidence']} == {'chapter_draft', 'approved_plan'}


def test_evidence_id_from_another_target_cannot_be_used():
    from ainovel.services.correction_context import build_correction_context, expand_compact_correction
    inputs = source_input()
    inputs['chapters'][0]['summary']['payload']['state_delta']['雇主'] = '旧名'
    pack = build_correction_context(inputs)
    foreign = next(e['evidence_id'] for e in pack['evidence'] if e['target_id'] == 't2')
    with pytest.raises(ValueError, match='unrelated'):
        expand_compact_correction({'corrections': [{'target_id': 't1', 'new_value': '新名',
            'evidence_ids': ['e1', foreign]}], 'unresolved_reasons': []}, pack)


def test_field_matching_does_not_treat_pointer_substrings_or_list_items_as_targets():
    from ainovel.services.correction_context import build_correction_context
    inputs = source_input()
    inputs['chapters'][0]['summary']['payload']['state_delta'] = {
        'case_status': {'state': '办理中', 'employer': '旧名（工程师）'},
        'new_items': [{'status': '尚未转交'}], 'characters_introduced': ['新名']}
    inputs['issues'] = ['state_delta.case_status.employer 的“旧名”应为“新名”。']
    pack = build_correction_context(inputs)
    assert [t['path'] for t in pack['targets']] == ['/state_delta/case_status/employer']


def test_clear_role_can_derive_name_from_dual_labels_without_quoted_suggestion():
    from ainovel.services.correction_context import local_evidence_proposal
    inputs = source_input(); inputs['issues'] = ['雇主姓名记录错误']
    proposal = local_evidence_proposal(inputs)
    assert proposal is not None and proposal.corrections[0].new_value == '新名'


def test_runner_resolves_compact_model_answer_with_usage_intact():
    from ainovel.services.correction_context import build_correction_context
    from ainovel.agents.runner import AgentRunner
    from ainovel.agents.correction_contracts import CorrectionProposal, CompactCorrectionProposal
    from ainovel.providers.contracts import ModelRequest, ModelResponse, ProviderProtocolError
    from ainovel.providers.fake import FakeProvider
    pack = build_correction_context(source_input())
    request = ModelRequest('scripted', '只纠错', pack, CompactCorrectionProposal.model_json_schema(), 8000, 16000, 600, {})
    answer = {'corrections': [{'target_id': 't1', 'new_value': '新名', 'evidence_ids': ['e1', 'e2']}], 'unresolved_reasons': []}
    response = ModelResponse(answer, None, 'ok', 100, 40, 1)
    run = AgentRunner().run_with_response(FakeProvider([response]), request, CorrectionProposal)
    assert run.result.corrections[0].path == '/state_delta/employer'
    assert run.response.output_tokens == 40
    answer['corrections'][0]['evidence_ids'] = ['e1', 'e99']
    with pytest.raises(ProviderProtocolError) as caught:
        AgentRunner().run_with_response(FakeProvider([response]), request, CorrectionProposal)
    assert caught.value.response.output_tokens == 40
