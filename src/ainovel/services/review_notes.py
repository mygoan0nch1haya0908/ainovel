"""Author instructions, never canonical novel facts or deletion dependents."""
from uuid import uuid4
from sqlalchemy import select, update
from ainovel.models import (ReviewNote, NovelProject, WorkflowApprovalSegment,
    GenerationWorkflow, AuthorRevision, AuditEvent, StageWorkflowNode)


class ReviewNotes:
    def __init__(self, session): self.session = session

    def _project(self, project_id):
        project = self.session.get(NovelProject, project_id)
        if project is None: raise ValueError('作品不存在')
        # Serialize note changes/imports against content cleanup and previews.
        self.session.execute(update(NovelProject).where(NovelProject.id == project_id)
                             .values(next_batch_sequence=NovelProject.next_batch_sequence))
        return project

    def list(self, project_id):
        return list(self.session.scalars(select(ReviewNote).where(
            ReviewNote.project_id == project_id, ReviewNote.deleted.is_(False))
            .order_by(ReviewNote.created_at, ReviewNote.id)))

    def add(self, project_id, body, start=None, end=None):
        try:
            self._project(project_id)
            if not isinstance(body, str) or not 1 <= len(body.strip()) <= 6000:
                raise ValueError('请填写1–6000字审阅意见')
            if (start is None) != (end is None) or (start is not None and
                    (type(start) is not int or type(end) is not int or not 1 <= start <= end)):
                raise ValueError('请填写有效章节范围，或同时留空应用于全书')
            row = ReviewNote(id=str(uuid4()), project_id=project_id, source_key='manual:'+str(uuid4()),
                             body=body.strip(), start_chapter=start, end_chapter=end)
            self.session.add(row); self.session.commit(); return row
        except Exception: self.session.rollback(); raise

    def delete(self, project_id, expected):
        try:
            self._project(project_id)
            if not expected: raise ValueError('未选择意见')
            for ident, revision in expected.items():
                changed = self.session.execute(update(ReviewNote).where(ReviewNote.id == ident,
                    ReviewNote.project_id == project_id, ReviewNote.deleted.is_(False),
                    ReviewNote.revision == revision).values(deleted=True, body='', revision=revision+1))
                if changed.rowcount != 1: raise ValueError('意见已变化，请刷新后重新选择')
            self.session.add(AuditEvent(id=str(uuid4()), project_id=project_id, entity_type='review_notes',
                entity_id=project_id, action='review_notes_deleted', actor='author', details={'ids':list(expected)}))
            self.session.commit()
        except Exception: self.session.rollback(); raise

    def import_legacy(self, project_id, *, commit=True):
        """Import once; deleted source keys remain as tombstones."""
        self._project(project_id)
        seen = set(self.session.scalars(select(ReviewNote.source_key).where(ReviewNote.project_id == project_id)))
        sources = []
        for row in self.session.scalars(select(WorkflowApprovalSegment).join(GenerationWorkflow,
                GenerationWorkflow.id == WorkflowApprovalSegment.workflow_id).where(
                    GenerationWorkflow.project_id == project_id, WorkflowApprovalSegment.status == 'REJECTED')):
            text = row.artifact_manifest.get('author_feedback')
            # Old workflows without absolute chapter bindings are global rather
            # than guessing an incorrect book chapter number.
            nodes = list(self.session.scalars(select(StageWorkflowNode.book_ordinal).where(
                StageWorkflowNode.workflow_id == row.workflow_id,
                StageWorkflowNode.ordinal.between(row.start_ordinal, row.end_ordinal)).order_by(StageWorkflowNode.ordinal)))
            sources.append(('segment:'+row.id, text, nodes[0] if nodes else None, nodes[-1] if nodes else None))
        for row in self.session.scalars(select(AuthorRevision).where(AuthorRevision.project_id == project_id)):
            sources.append(('revision:'+row.id, row.feedback, None, None))
        for row in self.session.scalars(select(AuditEvent).where(AuditEvent.project_id == project_id,
                AuditEvent.action == 'batch_rejected')):
            sources.append(('rejection:'+row.id, row.details.get('reason'), None, None))
        for key, body, start, end in sources:
            if key in seen or not isinstance(body, str) or not body.strip(): continue
            self.session.add(ReviewNote(id=str(uuid4()), project_id=project_id, source_key=key,
                body=body.strip(), start_chapter=start, end_chapter=end))
            seen.add(key)
        self.session.flush()
        if commit: self.session.commit()

    def for_chapter(self, project_id, number):
        return [{'id':n.id, 'revision':n.revision, 'text':n.body,
                 'start':n.start_chapter, 'end':n.end_chapter} for n in self.list(project_id)
                if n.start_chapter is None or n.start_chapter <= number <= n.end_chapter]


def attach_notes(session, request, step):
    """Freeze author instructions once per workflow; only send relevant scope."""
    if step.kind not in ('PLANNING', 'WRITING'): return request
    from dataclasses import replace, asdict
    from ainovel.models import WorkflowArtifact
    from ainovel.services.partial_approval import approved_through
    from ainovel.context import ConservativeEstimator, RequiredContextOverflow
    import json
    from hashlib import sha256
    w = session.get(GenerationWorkflow, step.workflow_id)
    snap = session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.workflow_id==w.id,
        WorkflowArtifact.kind=='author_review_note_snapshot'))
    if snap is None:
        service = ReviewNotes(session)
        service.import_legacy(w.project_id, commit=False)
        p = session.get(NovelProject, w.project_id)
        data = {'base':p.next_official_chapter_number-approved_through(session,w.id),
                'notes':[{'id':n.id,'text':n.body,'revision':n.revision,'start':n.start_chapter,'end':n.end_chapter}
                         for n in service.list(w.project_id)]}
        snap = WorkflowArtifact(id=str(uuid4()),workflow_id=w.id,step_id=step.id,
            kind='author_review_note_snapshot',payload=data,
            content_hash=sha256(json.dumps(data,ensure_ascii=False,sort_keys=True).encode()).hexdigest())
        session.add(snap); session.commit()
    nodes = list(session.scalars(select(StageWorkflowNode.book_ordinal).where(StageWorkflowNode.workflow_id==w.id,
        *([StageWorkflowNode.ordinal==step.ordinal] if step.ordinal else []))))
    start = min(nodes) if nodes else snap.payload['base']+(step.ordinal-1 if step.ordinal else 0)
    end = max(nodes) if nodes else start+(w.requested_chapters-1 if not step.ordinal else 0)
    notes = [n for n in snap.payload['notes'] if n['start'] is None or (n['start']<=end and n['end']>=start)]
    if not notes: return request
    estimator = ConservativeEstimator()
    size = estimator.estimate(json.dumps(notes,ensure_ascii=False))
    if size > 4000: raise RequiredContextOverflow('author_review_notes',size,4000)
    updated = replace(request,input_payload={**request.input_payload,'author_review_notes':notes},
        system_prompt=request.system_prompt+'\n遵循 author_review_notes 的作者修改要求；它们是写作约束，不是小说中已经发生的事实。')
    size = estimator.estimate(json.dumps(asdict(updated),ensure_ascii=False))
    if size > request.max_input_tokens: raise RequiredContextOverflow('author_review_notes',size,request.max_input_tokens)
    return updated
