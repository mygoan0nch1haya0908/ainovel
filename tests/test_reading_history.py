from uuid import uuid4

import pytest
from sqlalchemy import func, select, event

from test_orchestrator import ready_project, session_factory, clock
from test_partial_approval_service import two_ready
from test_reading import capture_queries
from ainovel.models import WorkflowArtifact, WorkflowStep, ModelAttempt


def add_history(session, w, count=1):
    current = session.scalar(select(WorkflowArtifact).join(WorkflowStep,
        WorkflowStep.active_artifact_id == WorkflowArtifact.id).where(
            WorkflowArtifact.workflow_id == w.id, WorkflowArtifact.kind == 'chapter_draft',
            WorkflowArtifact.ordinal == 1))
    rows = []
    for _ in range(count):
        row = WorkflowArtifact(id=str(uuid4()), workflow_id=w.id, step_id=current.step_id,
            kind='chapter_draft', ordinal=1, text_content='<script>旧稿正文</script>',
            payload={'title':'过期版本', 'body':'<script>旧稿正文</script>'}, content_hash='a'*64,
            visible_char_count=20)
        session.add(row)
        rows.append(row)
    session.commit()
    return current, rows


def test_workflow_uses_active_body_not_newer_unaccepted_history(client, session, two_ready):
    current, old = add_history(session, two_ready)
    queries, listener = capture_queries(client)
    try:
        page = client.get(f'/workflows/{two_ready.id}')
    finally:
        event.remove(client.app.state.engine, 'before_cursor_execute', listener)
    assert page.status_code == 200
    assert '旧稿正文' not in page.text and '过期版本' not in page.text
    assert current.payload['body'][:50] in page.text
    assert f'/workflows/{two_ready.id}/artifacts' in page.text
    # No unrestricted payload fetch for every historical artifact in a workflow.
    payload_reads = [q for q in queries if q.startswith('select workflow_artifacts.') and 'workflow_artifacts.payload' in q]
    assert payload_reads
    assert all('workflow_artifacts.id' in q.split('where')[-1] or 'limit' in q or 'join workflow_steps' in q for q in payload_reads)


def test_history_catalog_only_reads_paginated_metadata_and_detail_is_scoped(client, session, two_ready):
    current, old = add_history(session, two_ready, 51)
    path = f'/workflows/{two_ready.id}/artifacts'
    before = session.scalar(select(func.count()).select_from(ModelAttempt))
    queries, listener = capture_queries(client)
    try:
        catalog = client.get(path)
    finally:
        event.remove(client.app.state.engine, 'before_cursor_execute', listener)
    assert catalog.status_code == 200
    assert '旧稿正文' not in catalog.text
    assert catalog.text.count('查看内容</a>') == 50
    assert '?page=2' in catalog.text
    artifact_queries = [q for q in queries if 'from workflow_artifacts' in q]
    assert artifact_queries and all('workflow_artifacts.payload' not in q and 'workflow_artifacts.text_content' not in q for q in artifact_queries)
    assert client.get(path + '?page=2').status_code == 200
    assert client.get(path + '?page=999').status_code == 404
    detail = client.get(path + '/' + old[0].id)
    assert detail.status_code == 200 and '&lt;script&gt;旧稿正文&lt;/script&gt;' in detail.text
    assert '<script>旧稿正文</script>' not in detail.text
    assert client.get('/workflows/missing/artifacts/' + old[0].id).status_code == 404
    assert client.get(path + '/missing').status_code == 404
    assert session.scalar(select(func.count()).select_from(ModelAttempt)) == before


def test_internal_correction_ordinal_is_not_a_chapter_number(client, session, two_ready):
    step = WorkflowStep(id=str(uuid4()), workflow_id=two_ready.id, kind='CORRECTING',
        ordinal=-22, position=22, status='PAUSED', attempt_count=1)
    session.add(step)
    session.flush()
    session.add(ModelAttempt(id=str(uuid4()), step_id=step.id, attempt_number=1,
        status='FAILED', request_digest='a'*64, error_code='provider_protocol', error_detail='测试错误'))
    session.commit()
    page = client.get(f'/workflows/{two_ready.id}')
    assert page.status_code == 200
    assert '第 -22 章' not in page.text and '第 22 章' not in page.text
    assert '步骤 #22' in page.text
    assert '内部步骤编号，不是小说章号' in page.text


def test_completed_legacy_workflow_does_not_grant_approval_to_orphan_draft(client, session, two_ready):
    current, old = add_history(session, two_ready)
    session.get(WorkflowStep, current.step_id).active_artifact_id = None
    two_ready.status = 'COMPLETED'
    session.commit()
    page = client.get(f'/workflows/{two_ready.id}')
    assert page.status_code == 200 and '旧稿正文' in page.text
    assert '已获作者批准的章节正文' not in page.text
    assert '流程结束不代表每个历史版本均已批准' in page.text
    assert f'/projects/{two_ready.project_id}/reading' in page.text


@pytest.mark.parametrize('suffix', ['/missing', '?page=999'])
def test_missing_artifact_content_offers_safe_return_links(client, session, two_ready, suffix):
    path = f'/workflows/{two_ready.id}/artifacts'
    before = (two_ready.status, two_ready.revision,
              session.scalar(select(func.count()).select_from(ModelAttempt)))
    page = client.get(path + suffix)
    assert page.status_code == 404
    assert page.headers['content-type'].startswith('text/html')
    assert f'href="{path}"' in page.text
    assert f'href="/workflows/{two_ready.id}"' in page.text
    session.refresh(two_ready)
    assert (two_ready.status, two_ready.revision,
            session.scalar(select(func.count()).select_from(ModelAttempt))) == before


def test_missing_workflow_history_returns_to_project_list(client):
    for path in ['/workflows/missing/artifacts', '/workflows/missing/artifacts/missing']:
        page = client.get(path)
        assert page.status_code == 404
        assert page.headers['content-type'].startswith('text/html')
        assert '返回我的项目' in page.text
        assert '/workflows/missing/artifacts' not in page.text
