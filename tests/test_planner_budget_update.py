import pytest
from sqlalchemy import select
from test_orchestrator import ready_project
from test_context_policy import paused_fixture
from test_model_profiles import MemoryVault
from ainovel.models import WorkflowPromptSnapshot, AuditEvent
from ainovel.services.model_profiles import ModelProfileService, ProfileInput


def fixture(session, project):
    w, step, _ = paused_fixture(session, project)
    p = ModelProfileService(session, vault=MemoryVault()).create(
        ProfileInput('test', 'https://example.com/v1', 'remote', w.model_name, 1000000, 32000), api_key='fake')
    w.model_profile_version_id = p.version_id
    session.commit()
    return w, step


def test_paused_planner_budget_updates_snapshot_only_and_keeps_pause(session, ready_project):
    from ainovel.services.planner_budget import update_planner_input
    w, step = fixture(session, ready_project)
    old = (w.planner_output_tokens, w.total_input_token_limit, w.total_output_token_limit, w.writer_input_tokens)
    update_planner_input(session, w.id, w.revision, 64000, 'author')
    snap = session.scalar(select(WorkflowPromptSnapshot).where(WorkflowPromptSnapshot.workflow_id == w.id,
        WorkflowPromptSnapshot.role == 'batch_planner'))
    assert w.planner_input_tokens == snap.parameters['max_input_tokens'] == 64000
    assert (w.planner_output_tokens, w.total_input_token_limit, w.total_output_token_limit, w.writer_input_tokens) == old
    assert w.status == 'PAUSED_CONTEXT_OVERFLOW' and w.model_calls_used == 0
    assert session.scalar(select(AuditEvent).where(AuditEvent.action == 'planner_input_budget_updated')) is not None


@pytest.mark.parametrize('change', ['revision','used','lease','capacity','running'])
def test_budget_update_refuses_unsafe_change(session, ready_project, change):
    from ainovel.services.planner_budget import update_planner_input
    w, step = fixture(session, ready_project)
    revision = w.revision
    limit = 64000
    if change == 'revision': revision -= 1
    if change == 'used': w.model_calls_used = 1
    if change == 'lease':
        from datetime import datetime,timezone
        step.lease_owner, step.lease_expires_at = 'worker', datetime.now(timezone.utc)
    if change == 'capacity': limit = 1000000
    if change == 'running': w.status = 'PLANNING'
    session.commit()
    with pytest.raises(ValueError): update_planner_input(session, w.id, revision, limit, 'author')
    assert w.planner_input_tokens == 16000


def test_test_app_planner_configuration_reaches_new_workflow_snapshot(session, ready_project):
    from ainovel.chapter_test import CHAPTER_TEST_BUDGETS
    from ainovel.services.workflows import WorkflowService
    w = WorkflowService(session).start(ready_project.id, 'fake', 'demo', 1, CHAPTER_TEST_BUDGETS)
    snap = session.scalar(select(WorkflowPromptSnapshot).where(WorkflowPromptSnapshot.workflow_id == w.id,
        WorkflowPromptSnapshot.role == 'batch_planner'))
    assert snap.parameters['max_input_tokens'] == 64000


def test_planner_output_update_preserves_input_and_aggregate_budget(session, ready_project):
    from ainovel.services.planner_budget import update_planner_input
    w, _ = fixture(session, ready_project)
    total = w.total_output_token_limit
    update_planner_input(session, w.id, w.revision, 64000, 'author', output_limit=16000)
    snap = session.scalar(select(WorkflowPromptSnapshot).where(WorkflowPromptSnapshot.workflow_id == w.id,
        WorkflowPromptSnapshot.role == 'batch_planner'))
    assert (w.planner_input_tokens, w.planner_output_tokens) == (64000, 16000)
    assert snap.parameters == {'max_input_tokens':64000, 'max_output_tokens':16000}
    assert w.total_output_token_limit == total and w.model_calls_used == 0


@pytest.mark.parametrize('limit', [0, True, 32001, 1000000])
def test_planner_output_rejects_invalid_or_excess_capacity(session, ready_project, limit):
    from ainovel.services.planner_budget import update_planner_input
    w, _ = fixture(session, ready_project)
    with pytest.raises(ValueError):
        update_planner_input(session, w.id, w.revision, 64000, 'author', output_limit=limit)
    assert w.planner_output_tokens == 4000


def test_new_test_workflow_uses_16000_planning_output(session, ready_project):
    from ainovel.chapter_test import CHAPTER_TEST_BUDGETS
    from ainovel.services.workflows import WorkflowService
    w = WorkflowService(session).start(ready_project.id, 'fake', 'demo', 1, CHAPTER_TEST_BUDGETS)
    snap = session.scalar(select(WorkflowPromptSnapshot).where(WorkflowPromptSnapshot.workflow_id == w.id,
        WorkflowPromptSnapshot.role == 'batch_planner'))
    assert snap.parameters['max_output_tokens'] == 16000


def test_new_test_workflow_writer_budget_reaches_snapshot(session, ready_project):
    from ainovel.chapter_test import CHAPTER_TEST_BUDGETS
    from ainovel.services.workflows import WorkflowService
    w = WorkflowService(session).start(ready_project.id, 'fake', 'demo', 1, CHAPTER_TEST_BUDGETS)
    snap = session.scalar(select(WorkflowPromptSnapshot).where(
        WorkflowPromptSnapshot.workflow_id == w.id, WorkflowPromptSnapshot.role == 'chapter_writer'))
    assert w.writer_output_tokens == snap.parameters['max_output_tokens'] == 32000
    assert w.planner_output_tokens == 16000
