import json
import pytest
from ainovel.agents.contracts import ChapterSummaryDelta
from ainovel.agents.runner import AgentRunner
from ainovel.providers.contracts import ModelRequest
from ainovel.providers.diagnostics import ResponseFailure, safe_failure_detail
from ainovel.providers.fake import FakeProvider
from test_orchestrator import response


def run_summary(payload):
    request = ModelRequest('fake', '', {}, ChapterSummaryDelta.model_json_schema(), 1000, 1000, 60, {})
    return AgentRunner().run(FakeProvider([response(payload, 1)]), request, ChapterSummaryDelta)


@pytest.mark.parametrize('state,code', [('bad json','state_delta_json_invalid'), ('[]','state_delta_object_required'), (None,'state_delta_object_required')])
def test_summary_fields_survive_persistence_filter(state, code):
    with pytest.raises(ResponseFailure) as caught:
        run_summary({'summary':'本章结束', 'state_delta':state})
    error = caught.value
    detail = safe_failure_detail(error)
    assert 'state_delta' in detail and 'unknown_field' not in detail
    assert error.schema_issues[0]['type'] == code
    assert '预期' in detail and '实际' in detail
    assert '总章数' not in detail


def test_blank_summary_has_specific_code():
    with pytest.raises(ResponseFailure) as caught:
        run_summary({'summary':'  ', 'state_delta':{}})
    assert caught.value.schema_issues[0]['type'] == 'summary_blank'
    assert 'summary' in safe_failure_detail(caught.value)


def test_diagnostics_hide_arbitrary_keys_and_values():
    secret='sk-test-PRIVATE-NOVEL'
    with pytest.raises(ResponseFailure) as caught:
        run_summary({'summary':'ok', 'state_delta':secret, secret:secret})
    assert secret not in safe_failure_detail(caught.value)
    assert secret not in json.dumps(caught.value.schema_issues)


@pytest.mark.parametrize('state',[{}, '{"place":"城门"}'])
def test_valid_state_delta_representations(state):
    result=run_summary({'summary':'本章结束','state_delta':state})
    assert isinstance(result.state_delta, dict)
