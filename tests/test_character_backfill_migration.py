from alembic import command
from alembic.config import Config
from sqlalchemy import text, inspect
from ainovel.db import create_engine_for_url, database_readiness


def test_backfill_upgrade_preserves_old_tables_and_empty_downgrade(tmp_path, monkeypatch):
    url = f'sqlite+pysqlite:///{tmp_path / "backfill.db"}'
    monkeypatch.setenv('AINOVEL_DATABASE_URL', url)
    config = Config('alembic.ini')
    command.upgrade(config, '0015_auto_correction')
    engine = create_engine_for_url(url)
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO novel_projects (id,title,target_chars_min,target_chars_max,next_batch_sequence,next_official_chapter_number,created_at,updated_at) VALUES ('p','preserved',2000000,5000000,1,1,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"))
        tables = set(inspect(connection).get_table_names()) - {'alembic_version'}
        before = {table: connection.execute(text(f'SELECT * FROM "{table}"')).all() for table in tables}
    command.upgrade(config, 'head')
    assert database_readiness(engine) == (True, None)
    command.check(config)
    with engine.connect() as connection:
        for table, rows in before.items():
            assert connection.execute(text(f'SELECT * FROM "{table}"')).all() == rows
        assert connection.execute(text('PRAGMA foreign_key_check')).all() == []
    command.downgrade(config, '0015_auto_correction')
    assert 'character_backfill_jobs' not in inspect(engine).get_table_names()
    engine.dispose()
