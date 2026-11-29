from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text
from ainovel.db import create_engine_for_url
import pytest
from test_author_revision_sources import planned, draft_data
from test_workflow_web import ready_project, fake_provider, fake_registry, provider_registry, workflow


def test_revision_upgrade_preserves_old_data(tmp_path, monkeypatch):
    url = f"sqlite+pysqlite:///{tmp_path / 'revision.db'}"
    monkeypatch.setenv('AINOVEL_DATABASE_URL', url)
    config = Config('alembic.ini')
    command.upgrade(config, '0012_memory_scope_repair')
    engine = create_engine_for_url(url)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO novel_projects (id,title,target_chars_min,target_chars_max,next_batch_sequence,next_official_chapter_number,created_at,updated_at) VALUES ('p','preserved',2000000,5000000,1,1,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"))
        before = conn.execute(text('SELECT * FROM novel_projects')).all()
    command.upgrade(config, 'head')
    assert 'author_revisions' in inspect(engine).get_table_names()
    assert 'author_revision_runs' in inspect(engine).get_table_names()
    with engine.connect() as conn:
        assert conn.execute(text('SELECT * FROM novel_projects')).all() == before
        assert conn.execute(text('PRAGMA foreign_key_check')).all() == []
    command.check(config)
    command.downgrade(config, '0012_memory_scope_repair')
    assert 'author_revisions' not in inspect(engine).get_table_names()
    engine.dispose()


def test_nonempty_revision_migration_refuses_downgrade(session, planned, database_url, monkeypatch):
    from ainovel.services.author_revisions import AuthorRevisionService
    from ainovel.models import AuthorRevision
    row = AuthorRevisionService(session).create_draft(planned.project_id, draft_data(planned), 'author')
    monkeypatch.setenv('AINOVEL_DATABASE_URL', database_url)
    config = Config('alembic.ini')
    command.stamp(config, 'head')
    with pytest.raises(ValueError, match='Cannot discard'):
        command.downgrade(config, '0012_memory_scope_repair')
    session.expire_all()
    assert session.get(AuthorRevision, row.id).feedback == draft_data(planned).feedback
