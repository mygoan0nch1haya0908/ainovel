from sqlalchemy import select
from test_author_revision_sources import planned, draft_data
from test_workflow_web import ready_project, fake_provider, fake_registry, provider_registry, workflow, csrf
from ainovel.models import AuthorRevision


def test_save_preview_requires_no_model_call(client, session, planned, fake_provider):
    page = f'/workflows/{planned.id}/revisions/new'
    before = len(fake_provider.requests)
    token = csrf(client, page)
    response = client.post(f'/projects/{planned.project_id}/revisions', data={
        'csrf_token': token, 'kind': 'plan', 'source_workflow_id': planned.id,
        'feedback': '<script>alert(1)</script>降低信息密度'}, follow_redirects=False)
    assert response.status_code == 303
    result = client.get(response.headers['location'])
    assert result.status_code == 200
    assert '&lt;script&gt;' in result.text and '<script>alert(1)</script>' not in result.text
    assert len(fake_provider.requests) == before
    row = session.scalar(select(AuthorRevision))
    assert row.status == 'DRAFT'
    assert client.get(f'/revisions/{row.id}/diff').status_code == 200


def test_revision_run_requires_consent_and_cannot_replay(client, session, planned, fake_provider):
    from ainovel.services.author_revisions import AuthorRevisionService
    service = AuthorRevisionService(session)
    row = service.create_draft(planned.project_id, draft_data(planned), 'author')
    page = f'/revisions/{row.id}'
    token = csrf(client, page)
    prepared = client.post(page+'/prepare', data={'csrf_token': token,
        'expected_revision': 1, 'submission_token': 'web-prepare'}, follow_redirects=False)
    assert prepared.status_code == 303
    session.expire_all()
    child = service.get(row.id).child_workflow_id
    from ainovel.models import GenerationWorkflow
    child_revision = session.get(GenerationWorkflow, child).revision
    data = {'csrf_token': token, 'expected_workflow_revision': child_revision, 'request_token': 'web-run'}
    before = len(fake_provider.requests)
    assert client.post(page+'/run', data=data).status_code == 422
    assert len(fake_provider.requests) == before
    data['provider_consent'] = 'yes'
    assert client.post(page+'/run', data=data, follow_redirects=False).status_code == 303
    after = len(fake_provider.requests)
    assert after > before
    assert client.post(page+'/run', data=data, follow_redirects=False).status_code == 303
    assert len(fake_provider.requests) == after


def test_revision_post_requires_csrf(client, planned):
    response = client.post(f'/projects/{planned.project_id}/revisions', data={
        'kind': 'plan', 'source_workflow_id': planned.id, 'feedback': '修改'})
    assert response.status_code == 403


def test_invalid_edit_preserves_author_input(client, session, planned):
    from ainovel.services.author_revisions import AuthorRevisionService
    row = AuthorRevisionService(session).create_draft(planned.project_id, draft_data(planned), 'author')
    path = f'/revisions/{row.id}'
    token = csrf(client, path)
    response = client.post(path+'/edit', data={'csrf_token':token, 'expected_revision':99,
        'feedback':'不要丢失这一轮刚输入的意见'})
    assert response.status_code == 422
    assert '不要丢失这一轮刚输入的意见' in response.text
    session.refresh(row)
    assert row.feedback != '不要丢失这一轮刚输入的意见'
