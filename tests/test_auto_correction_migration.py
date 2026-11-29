from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text
from ainovel.db import create_engine_for_url
import pytest


@pytest.mark.parametrize('has_evidence',[False,True])
def test_new_tables_preserve_existing_rows_and_match_models(tmp_path,monkeypatch,has_evidence):
    url=f'sqlite+pysqlite:///{tmp_path / "correction.db"}'
    monkeypatch.setenv('AINOVEL_DATABASE_URL',url)
    cfg=Config('alembic.ini');command.upgrade(cfg,'0014_partial_approval')
    engine=create_engine_for_url(url)
    with engine.begin() as c:
        c.execute(text("INSERT INTO novel_projects (id,title,target_chars_min,target_chars_max,next_batch_sequence,next_official_chapter_number,created_at,updated_at) VALUES ('p','preserved',2000000,5000000,1,1,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"))
        old_tables=set(inspect(c).get_table_names())-{'alembic_version'}
        before={table:c.execute(text(f'SELECT * FROM "{table}"')).all() for table in old_tables}
    command.upgrade(cfg,'head')
    assert {'correction_cycles','character_entities','character_observations'} <= set(inspect(engine).get_table_names())
    with engine.connect() as c:
        for table,rows in before.items():
            assert c.execute(text(f'SELECT * FROM "{table}"')).all()==rows
        assert c.execute(text('PRAGMA foreign_key_check')).all()==[]
    command.check(cfg)
    if has_evidence:
        with engine.begin() as c:
            c.execute(text("INSERT INTO character_entities (id,project_id,name,revision,created_at,updated_at) VALUES ('person','p','人物',1,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"))
        with pytest.raises(ValueError,match='Cannot discard'):
            command.downgrade(cfg,'0014_partial_approval')
        with engine.connect() as c:
            assert c.execute(text('SELECT name FROM character_entities')).scalar()=='人物'
            assert c.execute(text('SELECT version_num FROM alembic_version')).scalar()=='0015_auto_correction'
    else:
        command.downgrade(cfg,'0014_partial_approval')
    engine.dispose()
