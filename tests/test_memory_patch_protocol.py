import json

import pytest

from ainovel.agents.memory_first import MEMORY_PROMPT, MemoryPatch
from ainovel.agents.runner import AgentRunner
from ainovel.providers.contracts import ModelRequest, ModelResponse
from ainovel.providers.diagnostics import ResponseFailure, safe_failure_detail
from ainovel.providers.fake import FakeProvider


def change(**overrides):
    return {'module': 'CHARACTERS', 'subject': '林舟', 'field': 'status',
            'value': '离开城门', 'quote': '林舟离开城门。', 'active': True, **overrides}


def run_patch(payload):
    request = ModelRequest('fake', MEMORY_PROMPT, {'body': '林舟离开城门。'},
                           MemoryPatch.model_json_schema(), 16000, 9216, 600,
                           {'schema_name': 'MemoryPatch'})
    response = ModelResponse(payload, None, 'test', 4847, 2591, 50941)
    return AgentRunner().run(FakeProvider([response]), request, MemoryPatch)


@pytest.mark.parametrize('field', ['status', 'current_location', '当前状态', '位置_2'])
def test_memory_field_labels_are_preserved_exactly(field):
    result = run_patch({'changes': [change(field=field)]})
    assert result.changes[0].field == field


@pytest.mark.parametrize('field', ['/status', 'state.status', '1status', '状态\n', '状态[0]', ''])
def test_memory_field_labels_reject_paths_and_invalid_characters(field):
    with pytest.raises(ResponseFailure):
        run_patch({'changes': [change(field=field)]})


@pytest.mark.parametrize('field', ['active', 'quote'])
def test_memory_diagnostics_preserve_required_field_and_actual_usage(field):
    item = change()
    del item[field]
    with pytest.raises(ResponseFailure) as caught:
        run_patch({'changes': [item]})
    detail = safe_failure_detail(caught.value)
    assert f'changes.0.{field}' in detail and '缺少必填字段' in detail
    assert caught.value.response.input_tokens == 4847
    assert caught.value.response.output_tokens == 2591


def test_boolean_type_is_clear_without_exposing_unknown_fields_or_values():
    private = 'sk-private-novel-value'
    with pytest.raises(ResponseFailure) as caught:
        run_patch({'changes': [change(active='true', **{private: private})]})
    detail = safe_failure_detail(caught.value)
    assert 'changes.0.active' in detail and '必须是布尔值' in detail
    assert 'unknown_field' in detail
    assert private not in detail + json.dumps(caught.value.schema_issues)


def test_memory_prompt_has_valid_complete_format_example():
    # Validate the example the model actually receives, not a second test-only copy.
    example = json.loads(MEMORY_PROMPT.split('格式示例：', 1)[1].splitlines()[0])
    patch = MemoryPatch.model_validate(example)
    assert len(patch.changes) == 1
    assert '必填' in MEMORY_PROMPT and 'true' in MEMORY_PROMPT and 'false' in MEMORY_PROMPT
    assert 'entity_id' in MEMORY_PROMPT
