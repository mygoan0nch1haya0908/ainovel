import pytest
from sqlalchemy import select
from test_orchestrator import ready_project, session_factory, clock
from test_partial_approval_service import two_ready


def test_notes_are_independent_and_deleted_imports_do_not_return(session, two_ready):
    from ainovel.services.review_notes import ReviewNotes
    from ainovel.services.partial_approval import PartialApprovalService
    from ainovel.models import ReviewNote
    w = two_ready
    p = PartialApprovalService(session)
    seg = p.prepare(w.id, 1, w.revision, 'author')
    p.reject(seg.id, seg.revision, '新人物首次出现要说明来意。', 'author')
    notes = ReviewNotes(session)
    notes.import_legacy(w.project_id)
    notes.import_legacy(w.project_id)
    rows = notes.list(w.project_id)
    assert len(rows) == 1 and rows[0].body == '新人物首次出现要说明来意。'
    note = rows[0]
    notes.delete(w.project_id, {note.id: note.revision})
    notes.import_legacy(w.project_id)
    assert notes.list(w.project_id) == []
    assert session.scalar(select(ReviewNote)).body == ''


def test_notes_scope_revision_and_cross_project(session, project):
    from ainovel.services.review_notes import ReviewNotes
    notes = ReviewNotes(session)
    note = notes.add(project.id, '不要重复介绍主角能力。', 2, 3)
    assert notes.for_chapter(project.id, 1) == []
    assert notes.for_chapter(project.id, 2)[0]['text'] == note.body
    with pytest.raises(ValueError): notes.delete(project.id, {note.id: note.revision + 1})
    with pytest.raises(ValueError): notes.delete('other-project', {note.id: note.revision})
    assert notes.list(project.id)[0].body == note.body
