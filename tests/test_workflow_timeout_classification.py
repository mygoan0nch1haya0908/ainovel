import pytest
from ainovel.providers.contracts import ProviderTimeout
from ainovel.services.workflows import WorkflowService


@pytest.mark.parametrize('source,phase,expected', [
    ('client', 'response_body', 'client_timeout_response_body'),
    ('client', 'response_headers', 'client_timeout_response_headers'),
    ('upstream', None, 'upstream_timeout'),
])
def test_workflow_preserves_timeout_origin(source, phase, expected):
    code, detail, retryable = WorkflowService._provider_failure(
        ProviderTimeout('private text', source=source, phase=phase))
    assert code == expected
    assert 'private text' not in detail
    assert retryable is False
