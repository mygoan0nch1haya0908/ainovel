from types import SimpleNamespace
import pytest
from test_provider_adapters import make_summary_request, FakeOpenAIClient, ollama_provider_with_transport
from ainovel.providers.openai import OpenAIProvider
from ainovel.providers.diagnostics import ResponseFailure, FailureReason


@pytest.mark.parametrize('status,reason,expected', [
    ('incomplete','max_output_tokens',FailureReason.TRUNCATED),
    ('incomplete','content_filter',FailureReason.REFUSED),
    ('in_progress',None,FailureReason.FINISH)])
def test_responses_rejects_even_parseable_incomplete_json(status,reason,expected):
    client=FakeOpenAIClient(SimpleNamespace(status=status,incomplete_details=SimpleNamespace(reason=reason),
        output_text='{"summary":"可解析但不完整","state_delta":{}}',id='test-id',
        usage=SimpleNamespace(input_tokens=31,output_tokens=4000)))
    with pytest.raises(ResponseFailure) as error:
        OpenAIProvider(client,allow_real_calls=True).generate(make_summary_request())
    assert error.value.reason==expected
    assert error.value.response.output_tokens==4000
    assert len(client.responses.calls)==1


def test_ollama_length_rejects_even_parseable_incomplete_json():
    provider,_=ollama_provider_with_transport({'done':True,'done_reason':'length',
        'message':{'content':'{"summary":"不完整"}'},'prompt_eval_count':100,'eval_count':4000})
    with pytest.raises(ResponseFailure) as error:
        provider.generate(make_summary_request())
    assert error.value.reason==FailureReason.TRUNCATED
    assert error.value.response.output_tokens==4000
