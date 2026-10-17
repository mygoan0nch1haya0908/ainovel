import json
import re
import pytest
from sqlalchemy import select
from test_orchestrator import ready_project
from test_memory_web import token
from test_memory_extraction_repair import failed_candidate
from ainovel.models import MemoryExtractionAttempt, MemoryCardVersion


def test_local_repair_preview_confirm_no_model_calls(client, session, ready_project):
    service, job, a, edited, provider = failed_candidate(session, ready_project)
    root = f'/memory-extractions/{job.id}/repair/{a.id}'
    page = client.get(root)
    assert page.status_code == 200 and '不调用模型' in page.text
    form = dict(csrf_token=token(page), project_id=job.project_id, revision=job.revision,
        result_json=json.dumps(edited))
    preview = client.post(root + '/preview', data=form)
    assert preview.status_code == 200 and '修改前' in preview.text and '修改后' in preview.text
    assert session.scalar(select(MemoryCardVersion)) is None
    form.update(fingerprint=re.search(r'name="fingerprint" value="([^"]+)"', preview.text)[1], author_confirm='yes')
    response = client.post(root + '/apply', data=form)
    assert response.status_code == 200
    assert len(provider.requests) == 1 and len(session.scalars(select(MemoryExtractionAttempt)).all()) == 1
    assert a.status == 'FAILED' and session.scalar(select(MemoryCardVersion)) is None
    assert client.post(root + '/apply', data=form).status_code == 422


def test_repair_page_guards_and_escapes(client, session, ready_project):
    _, job, a, edited, _ = failed_candidate(session, ready_project)
    root = f'/memory-extractions/{job.id}/repair/{a.id}'
    page = client.get(root)
    assert page.status_code == 200
    assert client.post(root + '/apply', data={}).status_code == 403
    form = dict(csrf_token=token(page), project_id='other', revision=job.revision, result_json=json.dumps(edited))
    assert client.post(root + '/preview', data=form).status_code == 404
    form['project_id'] = job.project_id
    edited['entries'][0]['text'] = '<script>alert(1)</script>'
    form['result_json'] = json.dumps(edited)
    p = client.post(root + '/preview', data=form)
    assert p.status_code == 200 and '<script>alert(1)</script>' not in p.text
    form['result_json'] = '中' * 90000
    assert client.post(root + '/preview', data=form).status_code == 422
    assert client.get(f'/memory-extractions/other/repair/{a.id}').status_code == 404


def test_diff_offers_repair_instead_of_dead_end(client, session, ready_project):
    _, job, a, _, _ = failed_candidate(session, ready_project)
    page = client.get(f'/memory-extractions/{job.id}/diff')
    assert f'/repair/{a.id}' in page.text


@pytest.mark.parametrize('entries', [[None], ['bad'], [{}], [{'kind': 'fact', 'text': None}]])
def test_malformed_manual_entries_never_crash_preview(client, session, ready_project, entries):
    _, job, a, _, _ = failed_candidate(session, ready_project)
    root = f'/memory-extractions/{job.id}/repair/{a.id}'
    page = client.get(root)
    response = client.post(root + '/preview', data=dict(csrf_token=token(page), project_id=job.project_id,
        revision=job.revision, result_json=json.dumps(dict(entries=entries, unresolved=[]))))
    assert response.status_code == 422
