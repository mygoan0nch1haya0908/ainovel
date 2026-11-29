"""Provenance-bound observations. Callers own transactions and model authorization."""
from hashlib import sha256
from uuid import uuid4
from copy import deepcopy
import re
from sqlalchemy import select, inspect, update
from ainovel.agents.correction_contracts import ChapterSummaryWithCharacters
from ainovel.models import (WorkflowArtifact, WorkflowStep, GenerationWorkflow,
    CharacterEntity, CharacterObservationRecord, AuditEvent)


class CharacterEvidenceError(ValueError):
    """Rejected model observation; completion must retain provider usage."""


class CharacterMemoryService:
    def __init__(self,session):
        self.session=session

    def point_scope(self,workflow_id,ordinal,*,include_dependencies=False):
        from ainovel.services.stages import StageService
        data=StageService(self.session).workflow_context(workflow_id,ordinal,scoped_memory=True)
        if not data or 'points' not in data:return []
        ids={p['point_id'] for p in data['points']}
        if include_dependencies:
            ids.update(d for p in data['points'] for d in p['dependencies'])
        return sorted(f"{data['roadmap_id']}:{ident}" for ident in ids)

    def resolve(self,observation_id,expected_revision,action,entity_id,actor):
        from ainovel.models import Chapter
        if not isinstance(actor,str) or not actor.strip() or action not in {'CREATE','LINK','REJECT'}:
            raise ValueError('explicit author identity decision required')
        try:
            self.session.execute(update(CharacterObservationRecord).where(CharacterObservationRecord.id==observation_id)
                .values(revision=CharacterObservationRecord.revision))
            self.session.expire_all()
            row=self.session.get(CharacterObservationRecord,observation_id)
            if not row or type(expected_revision) is not int or row.revision!=expected_revision or row.status not in ('CANDIDATE','PENDING'):
                raise ValueError('stale identity decision')
            body=self.session.get(WorkflowArtifact,row.body_id)
            if not self._active(body) or sha256(body.payload['body'].encode()).hexdigest()!=row.body_hash:
                raise ValueError('character body changed')
            prior=row.entity_id
            if action=='CREATE':
                if entity_id:raise ValueError('CREATE cannot link existing identity')
                if row.entity_id:raise ValueError('character already registered; use LINK to change attribution')
                entity=CharacterEntity(id=str(uuid4()),project_id=row.project_id,name=row.name)
                self.session.add(entity);self.session.flush();row.entity_id=entity.id
            elif action=='LINK':
                entity=self.session.get(CharacterEntity,entity_id) if entity_id else None
                if not entity or entity.project_id!=row.project_id:raise ValueError('invalid project entity')
                row.entity_id=entity.id
            row.status='REJECTED' if action=='REJECT' else 'CANDIDATE'
            row.revision+=1
            self.session.add(AuditEvent(id=str(uuid4()),project_id=row.project_id,entity_type='character_observation',
                entity_id=row.id,action='character_identity_resolved',actor=actor,
                details={'decision':action,'previous_entity_id':prior,'entity_id':row.entity_id}))
            if row.chapter_id and action!='REJECT':self._promote(row,self.session.get(Chapter,row.chapter_id))
            self.session.commit();return row
        except Exception:
            self.session.rollback();raise

    def _promote(self,row,chapter):
        from ainovel.agents.memory_contracts import MemoryEntryInput,SourceRef
        from ainovel.services.story_memory import StoryMemoryService
        from ainovel.models import StoryMemoryEntry
        if chapter is None or chapter.project_id!=row.project_id or chapter.status not in ('official','published'):
            raise ValueError('approved character chapter required')
        if sha256(chapter.body.encode()).hexdigest()!=row.body_hash:
            raise ValueError('approved character body mismatch')
        if not row.entity_id or not row.point_ids:
            row.status='PENDING';return
        ref=SourceRef(project_id=row.project_id,source_type='official_chapter',source_id=chapter.id,
            source_version=str(chapter.revision),content_hash=row.body_hash,field_path='/body')
        entry=MemoryEntryInput(kind='character',scope='local',text=row.name+('：'+row.identity if row.identity else ''),
            source_refs=[ref],entity_ids=[row.entity_id],point_ids=row.point_ids,
            effective_from=chapter.official_chapter_number+1,audience='author_only')
        StoryMemoryService(self.session).validate_refs(entry.source_refs)
        key='character:'+row.id
        if not self.session.scalar(select(StoryMemoryEntry.id).where(StoryMemoryEntry.project_id==row.project_id,
                StoryMemoryEntry.source_key==key,StoryMemoryEntry.state_scope=='official')):
            data=entry.model_dump(exclude={'entry_id','origin','author_locked'})
            self.session.add(StoryMemoryEntry(id=str(uuid4()),project_id=row.project_id,source_key=key,state_scope='official',**data))
        row.status='OFFICIAL';row.revision+=1

    def promote_batch(self,batch_id,actor):
        from ainovel.models import WritingBatch,Chapter
        from ainovel.services.partial_approval import original_ordinal
        if not inspect(self.session.connection()).has_table('character_observations'):return
        batch=self.session.get(WritingBatch,batch_id)
        if not batch or batch.status!='approved':raise ValueError('approved batch required')
        if not batch.source_workflow_id:return
        self.session.flush()
        for chapter in self.session.scalars(select(Chapter).where(Chapter.batch_id==batch.id)):
            for row in self.session.scalars(select(CharacterObservationRecord).where(
                    CharacterObservationRecord.workflow_id==batch.source_workflow_id,
                    CharacterObservationRecord.ordinal==original_ordinal(self.session,chapter),
                    CharacterObservationRecord.status.in_(('CANDIDATE','PENDING')))):
                body=self.session.get(WorkflowArtifact,row.body_id)
                summary=self.session.get(WorkflowArtifact,row.summary_id)
                if not self._active(body) or not self._active(summary):continue
                row.chapter_id=chapter.id
                from ainovel.services.writing_maintenance import maintenance_enabled
                from ainovel.services.creation_first import enabled as creation_first_enabled
                if not row.entity_id and row.status=='CANDIDATE' and (maintenance_enabled(self.session,row.workflow_id)
                        or creation_first_enabled(self.session,row.workflow_id)):
                    self._register_approved_identity(row,actor)
                self._promote(row,chapter)
                self.session.add(AuditEvent(id=str(uuid4()),project_id=row.project_id,entity_type='character_observation',
                    entity_id=row.id,action='character_chapter_approved',actor=actor,
                    details={'chapter_id':chapter.id,'status':row.status}))
        self.session.flush()

    def _register_approved_identity(self,row,actor):
        """Only after chapter approval. Ambiguous names/identities stay pending."""
        from ainovel.models import Chapter
        self.session.flush()  # Earlier chapters in this approval transaction count too.
        matches=list(self.session.scalars(select(CharacterEntity).where(
            CharacterEntity.project_id==row.project_id,CharacterEntity.name==row.name)))
        prior=self.session.execute(select(CharacterObservationRecord,Chapter).join(Chapter,
            CharacterObservationRecord.chapter_id==Chapter.id).where(
            CharacterObservationRecord.project_id==row.project_id,CharacterObservationRecord.name==row.name,
            CharacterObservationRecord.status.in_(('CANDIDATE','PENDING','OFFICIAL')),
            Chapter.status.in_(('official','published')))).all()
        valid=[person for person,chapter in prior
               if chapter.project_id==row.project_id and sha256(chapter.body.encode()).hexdigest()==person.body_hash]
        identities={person.identity for person in valid if person.identity}
        unresolved=any(person.id!=row.id and person.status=='PENDING' and not person.entity_id for person in valid)
        if len(matches)>1 or len(identities)>1 or unresolved or (row.identity and identities and identities!={row.identity}):
            row.status='PENDING';return
        if not matches:
            entity=CharacterEntity(id=str(uuid4()),project_id=row.project_id,name=row.name)
            self.session.add(entity);self.session.flush()
        else: entity=matches[0]
        row.entity_id=entity.id
        self.session.add(AuditEvent(id=str(uuid4()),project_id=row.project_id,entity_type='character_observation',
            entity_id=row.id,action='approved_character_registered',actor=actor,
            details={'entity_id':entity.id,'chapter_id':row.chapter_id,'created':not bool(matches)}))

    def install_snapshot(self,workflow_id: str):
        """Create the strict character schema inside the caller's transaction."""
        from ainovel.models import WorkflowPromptSnapshot
        existing=character_snapshot(self.session,workflow_id)
        if existing:
            return existing
        original=self.session.scalar(select(WorkflowPromptSnapshot).where(
            WorkflowPromptSnapshot.workflow_id==workflow_id,WorkflowPromptSnapshot.role=='chapter_summarizer'))
        if not original:
            raise ValueError('original summary snapshot missing')
        snapshot=WorkflowPromptSnapshot(id=str(uuid4()),workflow_id=workflow_id,role='chapter_summarizer_characters',
            prompt_version_id=original.prompt_version_id,
            prompt_body=original.prompt_body+'\n同时返回 character_observations。仅提取正文明确出现的人物与身份，不能猜测。引用 body_source 的来源标识及哈希；start/end 为 Python Unicode 字符位置，quote 必须与正文对应片段完全相同。不确定实体关联时 entity_id=null；没有人物时返回空列表。',
            output_schema=ChapterSummaryWithCharacters.model_json_schema(),parameters=deepcopy(original.parameters))
        self.session.add(snapshot)
        self.session.flush()
        return snapshot

    def enable(self,workflow_id: str,expected_revision: int,actor: str):
        from ainovel.services.partial_approval import PartialApprovalService
        from ainovel.models import WorkflowPromptSnapshot
        try:
            w=PartialApprovalService(self.session)._lock(workflow_id,expected_revision,actor,allow_segment=True)
            existing=character_snapshot(self.session,w.id)
            if existing:
                self.session.commit()
                return existing
            snapshot=self.install_snapshot(w.id)
            w.revision+=1
            self.session.add(AuditEvent(id=str(uuid4()),project_id=w.project_id,entity_type='workflow',entity_id=w.id,
                action='character_memory_enabled',actor=actor,details={'snapshot_id':snapshot.id}))
            self.session.commit();return snapshot
        except Exception:
            self.session.rollback();raise

    def _active(self,artifact):
        step=self.session.get(WorkflowStep,artifact.step_id) if artifact else None
        return bool(step and step.workflow_id==artifact.workflow_id and
            step.active_artifact_id==artifact.id and step.status=='COMPLETED')

    def register(self,summary_id: str,*,_confirmed_names=None) -> list[CharacterObservationRecord]:
        summary=self.session.get(WorkflowArtifact,summary_id)
        if not summary or summary.kind!='chapter_summary_delta' or not self._active(summary):
            raise ValueError('active accepted summary required')
        if 'character_observations' not in summary.payload:
            return []
        data=parse_summary(summary.payload)
        w=self.session.get(GenerationWorkflow,summary.workflow_id)
        body=self.session.scalar(select(WorkflowArtifact).join(WorkflowStep,
            WorkflowStep.active_artifact_id==WorkflowArtifact.id).where(
                WorkflowArtifact.workflow_id==w.id,WorkflowArtifact.ordinal==summary.ordinal,
                WorkflowArtifact.kind=='chapter_draft',WorkflowStep.status=='COMPLETED'))
        if not body or not self._active(body) or sha256(body.payload['body'].encode()).hexdigest()!=body.content_hash:
            raise ValueError('accepted body required')
        return self._register_observations(summary,body,data.character_observations,summary.ordinal,_confirmed_names=_confirmed_names)

    def register_extraction(self,artifact_id,body_id,ordinal):
        from ainovel.agents.correction_contracts import CharacterExtraction
        artifact=self.session.get(WorkflowArtifact,artifact_id)
        body=self.session.get(WorkflowArtifact,body_id)
        if (not artifact or artifact.kind!='character_extraction' or not self._active(artifact)
                or not body or not self._active(body) or body.kind!='chapter_draft'
                or body.workflow_id!=artifact.workflow_id or body.ordinal!=ordinal
                or sha256(body.payload['body'].encode()).hexdigest()!=body.content_hash):
            raise ValueError('current independent extraction and body required')
        data=CharacterExtraction.model_validate(artifact.payload)
        return self._register_observations(artifact,body,data.character_observations,ordinal)

    def _register_observations(self,summary,body,observations,ordinal,*,_confirmed_names=None):
        w=self.session.get(GenerationWorkflow,summary.workflow_id)
        # Validate all observations before adding any rows.
        for person in observations:
            for ref in person.evidence:
                if (ref.source_type!='chapter_draft' or ref.source_id!=body.id
                        or ref.source_version!=body.content_hash or ref.content_hash!=body.content_hash
                        or ref.field_path!='/body' or body.payload['body'][ref.start:ref.end]!=ref.quote):
                    raise ValueError('character evidence mismatch')
            quotes=[ref.quote for ref in person.evidence]
            evidence_names=[person.name,*(_confirmed_names or {}).get(person.name,[])]
            from ainovel.agents.memory_first import is_memory_patch,MemoryPatch
            if is_memory_patch(summary.payload.get('state_delta')):
                from ainovel.services.character_names import resolve_name
                patch=MemoryPatch.model_validate({'changes':summary.payload['state_delta']['changes']})
                for quote in quotes:
                    if person.name not in quote:
                        resolved=resolve_name(self.session,w.id,ordinal,person.name,quote,patch=patch.changes)
                        if resolved:evidence_names.append(resolved)
            if not any(name in quote for name in evidence_names for quote in quotes) or (person.identity and not any(person.identity in quote for quote in quotes)):
                raise ValueError('character identity not supported by exact evidence')
            if person.identity:
                pattern=re.escape(person.name)+r'\s*(?:是|[:：])\s*'+re.escape(person.identity)+r'(?=$|[\s，。；,.;])'
                if not any(re.search(pattern,quote) for quote in quotes):
                    raise ValueError('character identity relationship requires explicit evidence')
            if person.entity_id:
                entity=self.session.get(CharacterEntity,person.entity_id)
                if not entity or entity.project_id!=w.project_id:
                    raise ValueError('invalid character entity')
        records=[]
        for person in observations:
            row=self.session.scalar(select(CharacterObservationRecord).where(
                CharacterObservationRecord.workflow_id==w.id,
                CharacterObservationRecord.body_hash==body.content_hash,
                CharacterObservationRecord.observation_key==person.observation_key))
            if row:
                # Same key may never silently change identity or restore rejected data.
                if row.name!=person.name or row.identity!=person.identity or row.body_id!=body.id:
                    raise ValueError('observation key conflict')
                records.append(row);continue
            row=CharacterObservationRecord(id=str(uuid4()),project_id=w.project_id,workflow_id=w.id,
                body_id=body.id,body_hash=body.content_hash,summary_id=summary.id,ordinal=ordinal,
                observation_key=person.observation_key,name=person.name,identity=person.identity,
                evidence=[r.model_dump() for r in person.evidence],point_ids=self.point_scope(w.id,ordinal),
                # A model-supplied ID is a proposal, not authority to merge identities.
                entity_id=None,status='PENDING' if person.entity_id else 'CANDIDATE')
            self.session.add(row);records.append(row)
            self.session.add(AuditEvent(id=str(uuid4()),project_id=w.project_id,entity_type='character_observation',
                entity_id=row.id,action='character_candidate_registered',actor='system',
                details={'body_id':body.id,'summary_id':summary.id,'proposed_entity_id':person.entity_id}))
        self.session.flush()
        return records

    def candidates(self,workflow_id: str,before_ordinal: int) -> list[dict]:
        if not inspect(self.session.connection()).has_table('character_observations'):
            return []
        workflow=self.session.get(GenerationWorkflow,workflow_id)
        if not workflow or workflow.status in ('CANCELLED','REJECTED'):
            return []
        rows=self.session.scalars(select(CharacterObservationRecord).where(
            CharacterObservationRecord.workflow_id==workflow_id,
            CharacterObservationRecord.ordinal<before_ordinal,
            CharacterObservationRecord.status=='CANDIDATE').order_by(CharacterObservationRecord.ordinal,CharacterObservationRecord.id))
        result=[]
        allowed=set(self.point_scope(workflow_id,before_ordinal,include_dependencies=True))
        for row in rows:
            body=self.session.get(WorkflowArtifact,row.body_id)
            summary=self.session.get(WorkflowArtifact,row.summary_id)
            if not self._active(body) or not self._active(summary):
                continue
            if row.point_ids:
                if not allowed.intersection(row.point_ids):continue
            elif row.ordinal!=before_ordinal-1 or allowed:
                continue
            result.append({'kind':'candidate_character','id':row.id,'name':row.name,'identity':row.identity,
                'source_id':body.id,'source_hash':row.body_hash,'approved':False,'audience':'author_only'})
        return result

    def invalidate(self,body_ids: list[str],actor: str) -> None:
        if not inspect(self.session.connection()).has_table('character_observations'):
            return
        for row in self.session.scalars(select(CharacterObservationRecord).where(
                CharacterObservationRecord.body_id.in_(body_ids),
                CharacterObservationRecord.status.in_(('CANDIDATE','PENDING')),
                CharacterObservationRecord.chapter_id.is_(None))):
            row.status='INVALIDATED';row.revision+=1
            self.session.add(AuditEvent(id=str(uuid4()),project_id=row.project_id,entity_type='character_observation',
                entity_id=row.id,action='character_candidate_invalidated',actor=actor,details={'body_id':row.body_id}))


def character_snapshot(session,workflow_id):
    from ainovel.models import WorkflowPromptSnapshot
    return session.scalar(select(WorkflowPromptSnapshot).where(
        WorkflowPromptSnapshot.workflow_id==workflow_id,WorkflowPromptSnapshot.role=='chapter_summarizer_characters'))


def parse_summary(payload):
    from ainovel.agents.memory_first import StoredMemory, is_memory_patch
    if is_memory_patch(payload.get('state_delta')):
        return StoredMemory.model_validate(payload)
    from ainovel.agents.contracts import ChapterSummaryDelta
    schema=ChapterSummaryWithCharacters if 'character_observations' in payload else ChapterSummaryDelta
    return schema.model_validate(payload)
