from copy import deepcopy
import pytest
from test_orchestrator import ready_project
from test_memory_extraction_execution import extraction_fixture
from ainovel.agents.memory_contracts import MemoryEntryInput
from ainovel.services.memory_extraction_merge import validate_chunk_result
from ainovel.services.memory_validation import MemoryValidationError


def candidate(chunk, **fields):
    s = chunk['request']['input_payload']['source']
    return dict(entries=[dict(kind='fact', text='蒸汽与炼金术并存',
        references=[dict(source_id=s['source_id'], start=s['start'], end=s['end'])], **fields)], unresolved=[])


def test_global_fact_survives_validation_and_card_approval(session, ready_project):
    from ainovel.services.story_memory import StoryMemoryService
    from test_story_memory import all_entries
    service, job, _ = extraction_fixture(session, ready_project)
    result = validate_chunk_result(service.chunks(job.id)[0].snapshot,
        candidate(service.chunks(job.id)[0].snapshot, scope='global'))
    assert result['entries'][0]['scope'] == 'global'
    memory = StoryMemoryService(session)
    entries = all_entries(memory, ready_project.id)
    entries.append(MemoryEntryInput.model_validate(result['entries'][0]))
    card = memory.create_card(ready_project.id, entries, 'author')
    memory.approve_card(card.id, card.source_fingerprint, 'author')
    assert card.status == 'APPROVED'


@pytest.mark.parametrize('kind,expected', [('rule', 'global'), ('fact', 'local')])
def test_legacy_scope_default_is_kind_sensitive(session, ready_project, kind, expected):
    from ainovel.services.story_memory import StoryMemoryService
    from test_story_memory import all_entries
    entry = all_entries(StoryMemoryService(session), ready_project.id)[0].model_dump()
    entry.pop('scope', None)
    entry['kind'] = kind
    assert MemoryEntryInput.model_validate(entry).model_dump()['scope'] == expected


def test_local_rule_and_unscoped_local_fact_are_rejected(session, ready_project):
    from ainovel.services.story_memory import StoryMemoryService
    from test_story_memory import all_entries
    entry = all_entries(StoryMemoryService(session), ready_project.id)[0].model_dump()
    with pytest.raises(ValueError):
        MemoryEntryInput.model_validate({**entry, 'kind': 'rule', 'scope': 'local'})
    service, job, _ = extraction_fixture(session, ready_project)
    chunk = service.chunks(job.id)[0].snapshot
    with pytest.raises(MemoryValidationError) as error:
        validate_chunk_result(chunk, candidate(chunk, scope='local'))
    assert error.value.code == 'memory_scope_missing'


def test_locked_legacy_entry_scope_normalization_has_no_fake_diff(session, ready_project):
    from test_memory_extraction_merge import complete
    from ainovel.services.memory_extraction_merge import MemoryExtractionMergeService
    from ainovel.services.story_memory import StoryMemoryService
    from test_story_memory import all_entries
    memory = StoryMemoryService(session)
    e = all_entries(memory, ready_project.id)[0]
    e.author_locked = True
    card = memory.create_card(ready_project.id, [e], 'author')
    session.commit()
    service, job = complete(session, ready_project)
    snapshot = deepcopy(job.snapshot)
    for item in snapshot['base']:
        item.pop('scope', None)
    job.snapshot = snapshot
    session.commit()
    merge = MemoryExtractionMergeService(session)
    p = merge.preview(job.id)
    fixed = [MemoryEntryInput.model_validate(i).model_dump() for i in p['entries']]
    result = merge.merge(job.id, job.revision, p['fingerprint'], fixed, 'author', retained_obsolete_ids=p['obsolete_ids'])
    assert result.status == 'DRAFT'


def test_global_fact_selected_with_disclosure_and_budget_protection(session, ready_project):
    from test_scoped_context_selection import scoped_fixture
    from ainovel.services.scoped_context import ScopedContextService
    from ainovel.services.story_memory import StoryMemoryService
    from ainovel.models import WorkflowPromptSnapshot
    from ainovel.context import RequiredContextOverflow
    from sqlalchemy import select
    workflow, step, card, _ = scoped_fixture(session, ready_project, 1)
    memory = StoryMemoryService(session)
    entries = [MemoryEntryInput.model_validate(e) for e in card.entries]
    entries.append(MemoryEntryInput(kind='fact', scope='global', text='全书秘密背景',
        source_refs=entries[0].source_refs, audience='narratable', reveal_from=20))
    new = memory.create_card(ready_project.id, entries, 'author')
    memory.approve_card(new.id, new.source_fingerprint, 'author')
    session.commit()
    service = ScopedContextService(session)
    selection = service.select(workflow.id, step.id, card_id=new.id)
    fact = next(i for i in selection.required if i['kind'] == 'fact')
    assert fact['reason'] == 'global_fact' and fact['audience'] == 'author_only'
    assert fact['reveal_from'] == 20 and not selection.missing
    snap = session.scalar(select(WorkflowPromptSnapshot).where(
        WorkflowPromptSnapshot.workflow_id == workflow.id, WorkflowPromptSnapshot.role == 'batch_planner'))
    snap.parameters = {**snap.parameters, 'max_input_tokens': 100}
    session.commit()
    with pytest.raises(RequiredContextOverflow):
        service.build_request(workflow.id, step.id, card_id=new.id)


def test_scope_migration_preserves_legacy_rows_and_blocks_lossy_downgrade(tmp_path, monkeypatch):
    from alembic import command
    from alembic.config import Config
    from ainovel.db import create_engine_for_url
    from sqlalchemy import text
    url = f'sqlite+pysqlite:///{tmp_path / "scope.db"}'
    monkeypatch.setenv('AINOVEL_DATABASE_URL', url)
    config = Config('alembic.ini')
    command.upgrade(config, '0011_memory_rejected_result')
    command.upgrade(config, 'head')
    command.check(config)
    engine = create_engine_for_url(url)
    from sqlalchemy.orm import Session
    from ainovel.models import NovelProject, StoryMemoryEntry
    with Session(engine) as s:
        s.add(NovelProject(id='p', title='test', target_chars_min=2000000, target_chars_max=5000000))
        s.flush()
        s.add(StoryMemoryEntry(id='e', project_id='p', source_key='test', kind='fact', scope='global',
            text='world', source_refs=[], entity_ids=[], point_ids=[], effective_from=1, audience='author_only', state_scope='official'))
        s.commit()
    with pytest.raises(ValueError, match='global facts'):
        command.downgrade(config, '0011_memory_rejected_result')
    engine.dispose()


def test_downgrade_refuses_new_scope_json_even_for_ordinary_rule(tmp_path, monkeypatch):
    from alembic import command
    from alembic.config import Config
    from ainovel.db import create_engine_for_url
    from sqlalchemy.orm import Session
    from ainovel.models import NovelProject, MemoryCardVersion
    url = f'sqlite+pysqlite:///{tmp_path / "scope-json.db"}'
    monkeypatch.setenv('AINOVEL_DATABASE_URL', url)
    config = Config('alembic.ini')
    command.upgrade(config, 'head')
    engine = create_engine_for_url(url)
    with Session(engine) as s:
        s.add(NovelProject(id='p', title='test', target_chars_min=2000000, target_chars_max=5000000))
        s.flush()
        s.add(MemoryCardVersion(id='c', project_id='p', version_number=1,
            entries=[dict(kind='rule', scope='global', text='rule')], source_fingerprint='a'*64))
        s.commit()
    with pytest.raises(ValueError, match='scope'):
        command.downgrade(config, '0011_memory_rejected_result')
    engine.dispose()
