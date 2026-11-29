from uuid import uuid4

import pytest
from sqlalchemy import event, func, select

from ainovel.models import Chapter, ModelAttempt
from ainovel.services.batches import BatchService
from ainovel.services.projects import ProjectService


def capture_queries(client):
    queries = []
    def record(_conn, _cursor, statement, _params, _context, _many):
        queries.append(statement.lower())
    event.listen(client.app.state.engine, 'before_cursor_execute', record)
    return queries, record


def test_catalog_reads_metadata_only_and_has_real_approval_gate(client, session, project, official_outline, approved_chapter):
    service = BatchService(session)
    draft = service.create(project.id, official_outline.id, 1)
    service.save_candidate_chapter(draft.id, 1, '未批准新稿', '秘密草稿' * 1000, {})
    before = session.scalar(select(func.count()).select_from(ModelAttempt))
    queries, listener = capture_queries(client)
    try:
        page = client.get(f'/projects/{project.id}/reading')
    finally:
        event.remove(client.app.state.engine, 'before_cursor_execute', listener)
    assert page.status_code == 200
    assert '已批准章' in page.text and '未批准新稿' not in page.text
    assert '甲' * 100 not in page.text and '秘密草稿' not in page.text
    chapter_sql = [q for q in queries if 'from chapters' in q]
    assert chapter_sql and all('chapters.body' not in q and 'chapters.state_delta' not in q for q in chapter_sql)
    assert session.scalar(select(func.count()).select_from(ModelAttempt)) == before
    assert f'/projects/{project.id}/reading' in client.get(f'/projects/{project.id}').text


def test_reader_only_loads_selected_approved_chapter_and_escapes_text(client, session, project, official_outline, approved_chapter):
    service = BatchService(session)
    batch = service.create(project.id, official_outline.id, 1)
    second = service.save_candidate_chapter(batch.id, 1, '第二章', '<script>bad()</script>' + '乙' * 4500, {})
    service.mark_ready(batch.id)
    service.approve(batch.id, official_outline.id)
    service.publish_chapter(second.id)
    path = f'/projects/{project.id}/reading'
    page = client.get(path + '/2')
    assert page.status_code == 200
    assert '&lt;script&gt;bad()&lt;/script&gt;' in page.text
    assert '<script>bad()</script>' not in page.text
    assert '甲' * 100 not in page.text
    assert f'href="{path}/1"' in page.text
    assert f'href="{path}/3"' not in page.text
    assert '已发布' in page.text


def test_reader_hides_candidates_and_foreign_project_chapters(client, session, project, official_outline, approved_chapter):
    other = ProjectService(session).create('另一本书', 2_000_000, 5_000_000)
    assert client.get(f'/projects/{other.id}/reading/1').status_code == 404
    assert client.get(f'/projects/{project.id}/reading/2').status_code == 404
    assert client.get(f'/projects/{project.id}/reading/0').status_code == 422
    assert client.get('/projects/missing/reading').status_code == 404
    page = client.get(f'/projects/{other.id}/reading')
    assert page.status_code == 200 and '暂无已审核正文' in page.text


def test_catalog_is_paginated_and_detail_neighbors_use_official_number(client, session, project, approved_chapter):
    # Seed a long approved catalog; real approval/number allocation is exercised above.
    for number in range(2, 52):
        session.add(Chapter(id=str(uuid4()), batch_id=approved_chapter.batch_id,
            project_id=project.id, ordinal=number, official_chapter_number=number,
            title=f'标题-{number:03}', body=f'正文-{number:03}', visible_char_count=6,
            status='official', revision=1, state_delta={}))
    session.commit()
    path = f'/projects/{project.id}/reading'
    first = client.get(path)
    second = client.get(path + '?page=2')
    assert first.status_code == second.status_code == 200
    assert '标题-050' in first.text and '标题-051' not in first.text
    assert '标题-051' in second.text and '标题-050' not in second.text
    assert '?page=2' in first.text
    assert client.get(path + '?page=0').status_code == 422
    assert client.get(path + '?page=3').status_code == 404
    last = client.get(path + '/51')
    assert f'href="{path}/50"' in last.text and f'href="{path}/52"' not in last.text


def test_unapproved_batch_cannot_leak_numbered_body(client, session, project, approved_chapter):
    batch = BatchService(session).get(approved_chapter.batch_id)
    batch.status = 'rejected'
    session.commit()
    assert client.get(f'/projects/{project.id}/reading/1').status_code == 404
    assert '已批准章' not in client.get(f'/projects/{project.id}/reading').text


@pytest.mark.parametrize('suffix', ['/999', '?page=999'])
def test_missing_reading_content_has_html_navigation_without_side_effects(client, session, project, approved_chapter, suffix):
    path = f'/projects/{project.id}/reading'
    before = session.scalar(select(func.count()).select_from(ModelAttempt))
    page = client.get(path + suffix)
    assert page.status_code == 404
    assert page.headers['content-type'].startswith('text/html')
    assert f'href="{path}"' in page.text
    assert f'href="/projects/{project.id}"' in page.text
    assert '甲' * 100 not in page.text
    session.refresh(approved_chapter)
    assert approved_chapter.status == 'official'
    assert session.scalar(select(func.count()).select_from(ModelAttempt)) == before


def test_missing_project_reading_page_returns_to_project_list(client):
    for path in ['/projects/missing/reading', '/projects/missing/reading/1']:
        page = client.get(path)
        assert page.status_code == 404
        assert page.headers['content-type'].startswith('text/html')
        assert '返回我的项目' in page.text
        assert '/projects/missing/reading' not in page.text
