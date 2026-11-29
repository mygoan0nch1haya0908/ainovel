"""Explicit, preview-bound removal of prose, not of author instructions."""
import json
from hashlib import sha256
from uuid import uuid4
from sqlalchemy import select, update, delete, text, inspect
from ainovel import models as m
from ainovel.services.review_notes import ReviewNotes


def digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def references(value, ids):
    if isinstance(value, str): return any(ident in value for ident in ids)
    if isinstance(value, dict): return any(references(v, ids) for v in value.values())
    if isinstance(value, list): return any(references(v, ids) for v in value)
    return False


class ContentCleanup:
    def __init__(self, session): self.session = session

    def _rows(self, model, condition):
        return list(self.session.scalars(select(model).where(condition)))

    def _inventory(self, project_id, scope):
        if scope not in ('drafts', 'all'): raise ValueError('请选择清理范围')
        p = self.session.get(m.NovelProject, project_id)
        if not p: raise ValueError('作品不存在')
        chapters = self._rows(m.Chapter, m.Chapter.project_id == project_id)
        batches = self._rows(m.WritingBatch, m.WritingBatch.project_id == project_id)
        workflows = self._rows(m.GenerationWorkflow, m.GenerationWorkflow.project_id == project_id)
        wids = {w.id for w in workflows}
        artifacts = self._rows(m.WorkflowArtifact, m.WorkflowArtifact.workflow_id.in_(wids))
        official = [c for c in chapters if c.status in ('official', 'published') and c.official_chapter_number]
        approved_ids = {c.id for c in official}
        preserved_slots = {(r.workflow_id, r.original_ordinal) for r in self._rows(
            m.ApprovedWorkflowChapter, m.ApprovedWorkflowChapter.chapter_id.in_(approved_ids))}
        batch_by_id = {b.id:b for b in batches}
        mapped = {r.chapter_id for r in self._rows(m.ApprovedWorkflowChapter,
                  m.ApprovedWorkflowChapter.chapter_id.in_(approved_ids))}
        for c in official:
            if c.id not in mapped and batch_by_id[c.batch_id].source_workflow_id:
                preserved_slots.add((batch_by_id[c.batch_id].source_workflow_id, c.ordinal))
        selected = [c for c in chapters if c.status != 'deleted' and (scope == 'all' or c.id not in approved_ids)]
        removed = [a for a in artifacts if a.kind not in ('batch_plan', 'author_review_note_snapshot')
                   and (scope == 'all' or (a.workflow_id, a.ordinal) not in preserved_slots)]
        ids = {c.id for c in selected} | {a.id for a in removed}
        memories = self._rows(m.StoryMemoryEntry, m.StoryMemoryEntry.project_id == project_id)
        memories = [r for r in memories if references(r.source_refs, ids) or
                    r.state_scope.startswith(('pending:', 'workflow:'))]
        cards = self._rows(m.MemoryCardVersion, m.MemoryCardVersion.project_id == project_id)
        sources = self._rows(m.ContextSource, m.ContextSource.project_id == project_id)
        sources = [r for r in sources if references([r.source_id, r.canonical_source_id], ids | {r.id for r in memories})
                   or any(r.state_scope == 'workflow:'+wid for wid in wids)]
        affected_cards = [c for c in cards if any(references(e.get('source_refs', []), ids) for e in c.entries)]
        notes = self._rows(m.ReviewNote, m.ReviewNote.project_id == project_id)
        stages = self._rows(m.StoryStage, m.StoryStage.project_id == project_id)
        # Fingerprint includes the actual selected content, not just counts.
        tracked = [p] + chapters + workflows + artifacts + memories + cards + notes + stages
        signature = [[type(row).__name__, row.id,
            digest({c.key:getattr(row,c.key) for c in inspect(type(row)).columns
                    if c.key not in ('created_at', 'updated_at')})] for row in tracked]
        result = dict(project=p, scope=scope, selected=selected, artifacts=removed, workflows=workflows,
                      ids=ids, memories=memories, cards=cards, affected_cards=affected_cards,
                      sources=sources, batches=batches, stages=stages, official=official)
        result['preview'] = dict(scope=scope, project_id=project_id, title=p.title,
            fingerprint=digest([scope, sorted(signature)]),
            chapter_count=len(selected), official_count=sum(c.id in approved_ids for c in selected),
            working_chapters=len({(a.workflow_id,a.ordinal) for a in removed if a.kind in ('chapter_draft','chapter_work_draft') and a.text_content}),
            workflow_count=len(workflows), memory_count=len(memories), affected_cards=len(affected_cards),
            notes_count=sum(not n.deleted for n in notes),
            chapters=[{'title':c.title, 'number':c.official_chapter_number, 'approved':c.id in approved_ids} for c in selected])
        return result

    def preview(self, project_id, scope):
        return self._inventory(project_id, scope)['preview']

    def _assert_idle(self, project_id, wids):
        if (self.session.get(m.ProjectLLMClaim, project_id)
                or self.session.scalar(select(m.WorkflowStep.id).where(m.WorkflowStep.workflow_id.in_(wids),
                    (m.WorkflowStep.status == 'RUNNING') | m.WorkflowStep.lease_owner.is_not(None)))
                or self.session.scalar(select(m.ModelAttempt.id).join(m.WorkflowStep).where(
                    m.WorkflowStep.workflow_id.in_(wids), m.ModelAttempt.status == 'RUNNING'))
                or self.session.scalar(select(m.MemoryExtractionJob.id).where(
                    m.MemoryExtractionJob.project_id == project_id, m.MemoryExtractionJob.status == 'RUNNING'))
                or self.session.scalar(select(m.StageModelAttempt.id).join(m.StageRoadmapVersion).join(m.StoryStage).where(
                    m.StoryStage.project_id == project_id, m.StageModelAttempt.status == 'RUNNING'))):
            raise ValueError('仍有未结束调用，请先停止任务并核对用量；此次没有删除任何内容')

    def execute(self, project_id, scope, fingerprint, confirmation):
        try:
            # Serialize with generation, approval and notes. No write to prose until all checks pass.
            locked = self.session.execute(update(m.NovelProject).where(m.NovelProject.id == project_id)
                .values(next_batch_sequence=m.NovelProject.next_batch_sequence))
            if locked.rowcount != 1: raise ValueError('作品不存在')
            self.session.expire_all()
            data = self._inventory(project_id, scope); p = data['project']
            if confirmation != p.title or fingerprint != data['preview']['fingerprint']:
                raise ValueError('确认名称或预览版本不匹配，请重新预览')
            if not data['selected'] and not data['preview']['working_chapters']:
                raise ValueError('没有可删除的正文')
            wids = {w.id for w in data['workflows']}
            self._assert_idle(project_id, wids)
            ReviewNotes(self.session).import_legacy(project_id, commit=False)
            self._erase(data)
            self.session.add(m.AuditEvent(id=str(uuid4()), project_id=project_id,
                entity_type='project', entity_id=project_id, action='generated_content_removed', actor='author',
                details={k:v for k,v in data['preview'].items() if k != 'chapters'}))
            self.session.commit()
            return data['preview']
        except Exception: self.session.rollback(); raise

    def _erase(self, data):
        p = data['project']; ids = data['ids']; scope = data['scope']
        wids = {w.id for w in data['workflows']}; erased_artifacts = {a.id for a in data['artifacts']}
        for c in data['selected']:
            c.body=''; c.state_delta={}; c.visible_char_count=0; c.status='deleted'
            c.official_chapter_number=None; c.revision+=1
        for a in data['artifacts']:
            a.text_content=''; a.payload={'content_removed':True}; a.visible_char_count=0
            a.content_hash=sha256(b'').hexdigest()
        for w in data['workflows']:
            w.status='CANCELLED'; w.candidate_batch_id=None; w.revision+=1
            w.last_error_code='content_removed'; w.last_error_detail='正文已按作者选择清理；审阅意见另行保留。'
        steps = self._rows(m.WorkflowStep, m.WorkflowStep.workflow_id.in_(wids))
        for step in steps:
            if step.status != 'COMPLETED': step.status='CANCELLED'
            if step.active_artifact_id in erased_artifacts: step.active_artifact_id=None
            step.revision+=1
        for state in self._rows(m.ChapterDraftRepair, m.ChapterDraftRepair.writing_step_id.in_({s.id for s in steps})):
            step = next(s for s in steps if s.id == state.writing_step_id)
            if any(a.workflow_id==step.workflow_id and a.ordinal==step.ordinal and
                   a.kind in ('chapter_draft','chapter_work_draft') for a in data['artifacts']):
                state.latest_payload={}; state.visible_count=0; state.repair_pending=False; state.draft_revision+=1
        retained_batch_ids = {c.batch_id for c in data['official']} if scope == 'drafts' else set()
        for b in data['batches']:
            if b.id not in retained_batch_ids: b.status='deleted'
        for seg in self._rows(m.WorkflowApprovalSegment, m.WorkflowApprovalSegment.workflow_id.in_(wids)):
            if scope == 'all' or seg.status != 'APPROVED':
                # Opinions already copied out; identifiers and original feedback remain auditable.
                seg.status='CANCELLED'; seg.revision+=1
                seg.artifact_manifest={'content_removed':True, 'author_feedback':seg.artifact_manifest.get('author_feedback','')}
        for row in data['memories']:
            row.text=''; row.source_refs=[]; row.state_scope='deleted:'+row.id; row.entity_ids=[]
        for row in data['sources']:
            row.text=''; row.content_hash=sha256(b'').hexdigest(); row.state_scope='deleted:'+row.id
            if self.session.bind.dialect.name == 'sqlite' and inspect(self.session.bind).has_table('context_source_fts'):
                self.session.execute(text('DELETE FROM context_source_fts WHERE source_id=:id'), {'id':row.id})
        self._erase_copies(data, steps)
        if scope == 'all':
            self.session.execute(delete(m.ApprovedWorkflowChapter).where(m.ApprovedWorkflowChapter.workflow_id.in_(wids)))
            for stage in data['stages']: stage.confirmed_chapters=0; stage.revision+=1
            p.next_official_chapter_number=1
        if p.active_workflow_id in wids: p.active_workflow_id=None
        if p.active_batch_id in {b.id for b in data['batches']} and p.active_batch_id not in retained_batch_ids:
            p.active_batch_id=None
        self.session.flush()
        self._filter_cards(data)
        self._retire_characters(data)

    def _erase_copies(self, data, steps):
        wids={w.id for w in data['workflows']}; ids=data['ids']
        packets=select(m.ContextPacket.id).where(m.ContextPacket.workflow_id.in_(wids))
        self.session.execute(update(m.ContextPacketItem).where(m.ContextPacketItem.packet_id.in_(packets))
                             .values(text_snapshot='', selected=False))
        # Frozen snapshots are intentionally scrubbed only by this explicit destructive action.
        self.session.execute(update(m.AuthorRevision).where(m.AuthorRevision.source_workflow_id.in_(wids))
            .values(source_snapshot={}, status='CANCELLED', revision=m.AuthorRevision.revision+1))
        for row in self._rows(m.CorrectionCycle, m.CorrectionCycle.workflow_id.in_(wids)):
            row.proposal=None; row.bindings={}; row.reasons=['正文已由作者清理，纠错停止。']; row.status='AUTHOR'; row.revision+=1
        for row in self._rows(m.CharacterBackfillJob, m.CharacterBackfillJob.workflow_id.in_(wids)):
            row.bindings={}; row.status='FAILED'; row.revision+=1
        for job in self._rows(m.MemoryExtractionJob, m.MemoryExtractionJob.project_id == data['project'].id):
            chunks=self._rows(m.MemoryExtractionChunk, m.MemoryExtractionChunk.job_id==job.id)
            if not references([job.snapshot]+[c.snapshot for c in chunks], ids): continue
            job.snapshot={}; job.status='CANCELLED'; job.error_code='content_removed'; job.revision+=1
            for chunk in chunks: chunk.snapshot={}; chunk.result=None; chunk.status='CANCELLED'
            chunk_ids={c.id for c in chunks}
            self.session.execute(update(m.MemoryExtractionAttempt).where(m.MemoryExtractionAttempt.chunk_id.in_(chunk_ids))
                                 .values(rejected_result=None, diagnostic=None))
            self.session.execute(update(m.MemoryExtractionRepair).where(m.MemoryExtractionRepair.job_id==job.id)
                                 .values(result={}))

    def _filter_cards(self, data):
        if not data['affected_cards']: return
        newest=max(data['cards'],key=lambda c:c.version_number)
        latest_entries=[e for e in newest.entries if not references(e.get('source_refs',[]),data['ids'])]
        # Remove deleted-source content even from old versions, so it cannot be reimported.
        for card in data['affected_cards']:
            entries=[e for e in card.entries if not references(e.get('source_refs',[]),data['ids'])]
            self.session.execute(update(m.MemoryCardVersion).where(m.MemoryCardVersion.id==card.id)
                .values(entries=entries, source_fingerprint=digest(['content_removed', entries])))
        if newest in data['affected_cards']:
            from ainovel.services.story_memory import StoryMemoryService
            self.session.flush()
            self.session.add(m.MemoryCardVersion(id=str(uuid4()),project_id=newest.project_id,
                version_number=newest.version_number+1,parent_id=newest.id,entries=latest_entries,
                status='DRAFT',source_fingerprint=StoryMemoryService(self.session).fingerprint(newest.project_id)))
        card_ids={c.id for c in data['affected_cards']}
        self.session.execute(update(m.WorkflowContextPolicy).where(m.WorkflowContextPolicy.card_id.in_(card_ids)).values(active=False))

    def _retire_characters(self, data):
        observations=self._rows(m.CharacterObservationRecord, m.CharacterObservationRecord.project_id==data['project'].id)
        affected=[o for o in observations if o.body_id in data['ids'] or o.chapter_id in data['ids'] or o.summary_id in data['ids']]
        possible={o.entity_id for o in affected if o.entity_id}
        for o in affected:
            o.status='INVALIDATED'; o.identity=''; o.evidence=[]; o.entity_id=None; o.revision+=1
        self.session.flush()
        protected={o.entity_id for o in observations if o.entity_id}
        for card in self._rows(m.MemoryCardVersion,m.MemoryCardVersion.project_id==data['project'].id):
            protected.update(i for e in card.entries for i in e.get('entity_ids',[]))
        for row in self._rows(m.StoryMemoryEntry,m.StoryMemoryEntry.project_id==data['project'].id):
            protected.update(row.entity_ids)
        manual=[c.content for c in self._rows(m.ConstitutionVersion,m.ConstitutionVersion.project_id==data['project'].id)]
        outlines=select(m.OutlineVersion.id).where(m.OutlineVersion.project_id==data['project'].id)
        manual += [n.payload for n in self._rows(m.OutlineNode,m.OutlineNode.outline_version_id.in_(outlines))]
        raw=json.dumps(manual,ensure_ascii=False)
        for entity in self._rows(m.CharacterEntity,m.CharacterEntity.id.in_(possible-protected)):
            if entity.name not in raw: self.session.delete(entity)
