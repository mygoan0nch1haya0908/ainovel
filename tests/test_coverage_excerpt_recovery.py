import pytest

from ainovel.services.draft_repair import coverage_excerpt_is_valid


@pytest.mark.parametrize('separator', ['……', '…', '...'])
def test_coverage_accepts_unique_ordered_exact_fragments(separator):
    first = '他把拓片一件一件拿过去比'
    last = '十二项写完，纸的下半张是空的。'
    assert coverage_excerpt_is_valid(first+'，逐项登记。'+last, first+separator+last)


@pytest.mark.parametrize('body,excerpt', [
    ('他把拓片一件一件拿过去比，随后收好。', '他把拓片一件一件拿过去比……他已经证明了全部猜想。'),
    ('十二项写完，纸的下半张是空的。他把拓片一件一件拿过去比', '他把拓片一件一件拿过去比……十二项写完，纸的下半张是空的。'),
    ('他把拓片一件一件拿过去比。他把拓片一件一件拿过去比。十二项写完，纸的下半张是空的。', '他把拓片一件一件拿过去比……十二项写完，纸的下半张是空的。'),
    ('他来了，后来又走了。', '他……走了。'),
    ('他把拓片一件一件拿过去比', '……'),
])
def test_coverage_rejects_fabrication_reordering_ambiguity_and_weak_fragments(body, excerpt):
    assert not coverage_excerpt_is_valid(body, excerpt)


def test_literal_ellipsis_remains_valid():
    assert coverage_excerpt_is_valid('他说：等等……别走。', '等等……别走。')


from test_orchestrator import ready_project, session_factory, clock, make_orchestrator
from test_creation_first_flow import start, script


def test_saved_coverage_recovery_preserves_body_usage_and_batch_approval(
        session, ready_project, clock, session_factory, monkeypatch):
    from ainovel.services import workflows
    from ainovel.models import WorkflowStep, WorkflowArtifact
    from ainovel.services.draft_repair import recover_saved_coverage
    from ainovel.providers.fake import FakeProvider
    from sqlalchemy import select
    w = start(session, ready_project, clock)
    p = FakeProvider(script())
    o = make_orchestrator(session_factory, p, clock)
    o.advance(w.id)
    workflows.WorkflowService(session, clock=clock).approve_plan(w.id, 'author')
    o.advance(w.id)
    with monkeypatch.context() as m:
        m.setattr(workflows, 'coverage_is_valid', lambda *a: False)
        assert o.advance(w.id).status == 'PAUSED_REVIEW'
    session.expire_all()
    calls = w.model_calls_used
    coverage = session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.kind == 'chapter_coverage'))
    original = coverage.payload
    for invalid in (
        {**original, 'goal': {'passed': True, 'excerpt': '正文不存在的内容不能作为通过依据。'}},
        {**original, 'conflicts': [{'level': 4, 'depends_on_next': True}]},
    ):
        coverage.payload = invalid
        session.commit()
        with pytest.raises(ValueError):
            recover_saved_coverage(session, w.id, w.revision)
        session.expire_all()
        assert w.status == 'PAUSED_REVIEW' and w.model_calls_used == calls
    coverage.payload = original
    session.commit()
    with pytest.raises(ValueError):
        recover_saved_coverage(session, w.id, w.revision - 1)
    recover_saved_coverage(session, w.id, w.revision)
    session.expire_all()
    assert w.status == 'GENERATING_CHAPTERS' and w.model_calls_used == calls
    step = session.scalar(select(WorkflowStep).where(
        WorkflowStep.workflow_id == w.id, WorkflowStep.position == w.current_position))
    assert step.kind == 'SUMMARIZING' and step.status == 'PENDING'
    assert session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.kind == 'chapter_draft'))
    with pytest.raises(ValueError):
        recover_saved_coverage(session, w.id, w.revision)
    assert o.run_until_blocked(w.id).status == 'AWAITING_CONTENT_APPROVAL'
    assert len(p.requests) == 4
