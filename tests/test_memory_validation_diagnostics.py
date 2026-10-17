from copy import deepcopy
from dataclasses import replace
import json
import pytest
from sqlalchemy import select
from test_orchestrator import ready_project
from test_memory_extraction_execution import extraction_fixture, ExtractionProvider
from ainovel.models import MemoryExtractionAttempt


@pytest.mark.parametrize('change,code', [
    ('source', 'memory_reference_source'), ('range', 'memory_reference_range'),
    ('identity', 'memory_entry_identity'), ('point', 'memory_point_unknown'),
    ('scope', 'memory_scope_missing'), ('fields', 'memory_entry_schema'),
])
def test_local_rejection_keeps_response_evidence_and_quarantine(session, ready_project, change, code):
    service, job, auth = extraction_fixture(session, ready_project)
    class Invalid(ExtractionProvider):
        def generate(self, request):
            response = super().generate(request)
            e = response.structured['entries'][0]
            if change == 'source': e['references'][0]['source_id'] = 'PRIVATE-WRONG-ID'
            if change == 'range': e['references'][0]['end'] += 100
            if change == 'identity': e['replaces_entry_id'] = 'PRIVATE-WRONG-ID'
            if change == 'point': e['point_ids'] = ['PRIVATE-WRONG-ID']
            if change == 'scope': e['kind'] = 'fact'
            if change == 'fields': e.update(effective_from=3, effective_until=2)
            return replace(response, diagnostic={'http_status':200, 'elapsed_seconds':359.088,
                'request_id':'request-1', 'actual_prompt_tokens':100, 'completion_tokens':50})
    provider = Invalid()
    service.run_next(job.id, auth, provider)
    a = session.scalar(select(MemoryExtractionAttempt))
    assert a.error_code == code
    assert a.diagnostic['error_layer'] == 'local_memory_validator'
    assert a.diagnostic['http_status'] == 200 and a.diagnostic['elapsed_seconds'] == 359.088
    assert a.diagnostic['request_id'] == 'request-1' and a.diagnostic['usage_known'] is True
    assert a.diagnostic['validation_entry_index'] == 0
    assert 'PRIVATE' not in json.dumps(a.diagnostic)
    assert a.rejected_result is not None
    assert service.chunks(job.id)[0].result is None and job.status == 'PAUSED'
    from ainovel.services.memory_extraction_merge import MemoryExtractionMergeService
    assert MemoryExtractionMergeService(session).preview(job.id)['blockers']
    with pytest.raises(ValueError): service.run_next(job.id, auth, provider)
    assert len(provider.requests) == 1


def test_600_seconds_are_reported_without_180_second_clamp():
    from ainovel.providers.request_diagnostics import trace_request
    from test_compatible_provider import request
    req = replace(request(), timeout_seconds=600)
    with trace_request(req, 'https://example.com/v1', 'fake') as state:
        pass
    assert state['diagnostic']['timeout_seconds'] == 600


def test_quarantine_migration_exists_and_matches_model(tmp_path, monkeypatch):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect
    from ainovel.db import create_engine_for_url
    url = f'sqlite+pysqlite:///{tmp_path / "quarantine.db"}'
    monkeypatch.setenv('AINOVEL_DATABASE_URL', url)
    config = Config('alembic.ini')
    command.upgrade(config, '0010_memory_extraction')
    command.upgrade(config, 'head')
    engine = create_engine_for_url(url)
    assert 'rejected_result' in {c['name'] for c in inspect(engine).get_columns('memory_extraction_attempts')}
    command.check(config)
    command.downgrade(config, '0010_memory_extraction')
    engine.dispose()
