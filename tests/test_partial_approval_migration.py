from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text
from ainovel.db import create_engine_for_url
from test_orchestrator import ready_project, session_factory, clock, make_orchestrator


def test_upgrade_preserves_old_rows_and_changes_batch_uniqueness(tmp_path, monkeypatch):
    url=f"sqlite+pysqlite:///{tmp_path / 'partial.db'}"
    monkeypatch.setenv('AINOVEL_DATABASE_URL',url)
    config=Config('alembic.ini')
    command.upgrade(config,'0013_author_revisions')
    engine=create_engine_for_url(url)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO novel_projects (id,title,target_chars_min,target_chars_max,next_batch_sequence,next_official_chapter_number,created_at,updated_at) VALUES ('p','preserved',2000000,5000000,1,1,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"))
        before=conn.execute(text('select * from novel_projects')).all()
    command.upgrade(config,'head')
    assert 'workflow_approval_segments' in inspect(engine).get_table_names()
    assert 'approved_workflow_chapters' in inspect(engine).get_table_names()
    assert ['source_workflow_id'] in [v['column_names'] for v in inspect(engine).get_indexes('writing_batches')]
    assert ['source_workflow_id'] not in [v['column_names'] for v in inspect(engine).get_unique_constraints('writing_batches')]
    with engine.connect() as conn:
        assert conn.execute(text('select * from novel_projects')).all()==before
        assert conn.execute(text('pragma foreign_key_check')).all()==[]
    command.check(config)
    command.downgrade(config,'0013_author_revisions')
    assert ['source_workflow_id'] in [v['column_names'] for v in inspect(engine).get_unique_constraints('writing_batches')]
    engine.dispose()


def test_populated_legacy_approval_backfills_without_changing_content(session,ready_project,session_factory,clock,database_url,monkeypatch):
    from ainovel.services.workflows import WorkflowService,DEFAULT_BUDGETS
    from ainovel.providers.demo import DemoFakeProvider
    from ainovel.services.batches import BatchService
    w=WorkflowService(session,clock=clock).start(ready_project.id,'fake','demo',1,DEFAULT_BUDGETS,generation_version=2)
    o=make_orchestrator(session_factory,DemoFakeProvider(),clock)
    o.advance(w.id);WorkflowService(session,clock=clock).approve_plan(w.id,'author')
    result=o.run_until_blocked(w.id)
    BatchService(session).approve(result.candidate_batch_id,w.base_outline_version_id)
    workflow_id=w.id;session.close()
    monkeypatch.setenv('AINOVEL_DATABASE_URL',database_url);config=Config('alembic.ini')
    command.stamp(config,'head');command.downgrade(config,'0013_author_revisions')
    engine=create_engine_for_url(database_url)
    tables=('chapters','generation_workflows','model_attempts','workflow_artifacts','writing_batches')
    with engine.connect() as c:before={t:c.execute(text(f'SELECT * FROM {t} ORDER BY id')).all() for t in tables}
    command.upgrade(config,'head')
    with engine.connect() as c:
        assert {t:c.execute(text(f'SELECT * FROM {t} ORDER BY id')).all() for t in tables}==before
        assert c.execute(text('SELECT workflow_id,original_ordinal FROM approved_workflow_chapters')).all()==[(workflow_id,1)]
        assert c.execute(text('PRAGMA foreign_key_check')).all()==[]
    engine.dispose()
