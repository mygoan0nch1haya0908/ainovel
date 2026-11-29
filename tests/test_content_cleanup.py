import pytest
from sqlalchemy import select


@pytest.mark.parametrize('scope', ['drafts', 'all'])
def test_cleanup_protects_notes_settings_and_selected_scope(session, approved_chapter, scope):
    from ainovel.models import Chapter, NovelProject, ModelAttempt
    from ainovel.services.batches import BatchService
    from ainovel.services.review_notes import ReviewNotes
    from ainovel.services.content_cleanup import ContentCleanup
    p = session.get(NovelProject, approved_chapter.project_id)
    bs = BatchService(session)
    batch = bs.create(p.id, p.official_outline_version_id, 1)
    bs.save_candidate_chapter(batch.id, 1, '待删除草稿', '旧候选正文' * 1000, {})
    note = ReviewNotes(session).add(p.id, '下一次不要提前揭示真相。')
    cleanup = ContentCleanup(session)
    preview = cleanup.preview(p.id, scope)
    assert approved_chapter.body
    counts = session.query(ModelAttempt).count()
    cleanup.execute(p.id, scope, preview['fingerprint'], p.title)
    session.expire_all()
    assert ReviewNotes(session).list(p.id)[0].id == note.id
    assert p.official_outline_version_id
    assert session.query(ModelAttempt).count() == counts
    drafts = session.scalars(select(Chapter).where(Chapter.batch_id == batch.id)).all()
    assert all(not c.body and c.status == 'deleted' for c in drafts)
    assert bool(approved_chapter.body) == (scope == 'drafts')
    assert p.next_official_chapter_number == (2 if scope == 'drafts' else 1)
    with pytest.raises(ValueError): cleanup.execute(p.id, scope, preview['fingerprint'], p.title)


def test_preview_is_stale_when_notes_or_body_change(session, approved_chapter):
    from ainovel.models import NovelProject
    from ainovel.services.content_cleanup import ContentCleanup
    from ainovel.services.review_notes import ReviewNotes
    p = session.get(NovelProject, approved_chapter.project_id)
    service = ContentCleanup(session)
    preview = service.preview(p.id, 'all')
    ReviewNotes(session).add(p.id, '新增意见')
    with pytest.raises(ValueError): service.execute(p.id, 'all', preview['fingerprint'], p.title)
    assert approved_chapter.body


def test_running_call_blocks_delete(session, approved_chapter):
    from ainovel.models import NovelProject, ProjectLLMClaim
    from ainovel.services.content_cleanup import ContentCleanup
    p = session.get(NovelProject, approved_chapter.project_id)
    service = ContentCleanup(session); preview = service.preview(p.id, 'all')
    session.add(ProjectLLMClaim(project_id=p.id, owner_id='active-test-request'))
    session.commit()
    with pytest.raises(ValueError): service.execute(p.id, 'all', preview['fingerprint'], p.title)
    assert approved_chapter.body


def test_source_memory_removed_but_manual_memory_preserved_and_rollback_atomic(session,approved_chapter,monkeypatch):
    from uuid import uuid4
    from ainovel.models import NovelProject, StoryMemoryEntry
    from ainovel.services.content_cleanup import ContentCleanup
    p=session.get(NovelProject,approved_chapter.project_id)
    def entry(key,refs):
        row=StoryMemoryEntry(id=str(uuid4()),project_id=p.id,source_key=key,kind='fact',scope='global',
            text='仅用于测试的状态',source_refs=refs,entity_ids=[],point_ids=[],effective_from=1,
            audience='narratable',state_scope='official')
        session.add(row);return row
    derived=entry('derived',[{'source_id':approved_chapter.id}])
    manual=entry('manual',[{'source_id':'author-constitution'}]);session.commit()
    service=ContentCleanup(session);preview=service.preview(p.id,'all')
    with monkeypatch.context() as patch:
        patch.setattr(service,'_erase_copies',lambda *args:(_ for _ in ()).throw(RuntimeError('test rollback')))
        with pytest.raises(RuntimeError): service.execute(p.id,'all',preview['fingerprint'],p.title)
    session.expire_all();assert approved_chapter.body and derived.text
    service.execute(p.id,'all',preview['fingerprint'],p.title)
    session.expire_all()
    assert not derived.text and derived.state_scope.startswith('deleted:')
    assert manual.text and manual.state_scope=='official'
