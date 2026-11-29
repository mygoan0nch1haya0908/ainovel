"""Versioned, evidence-bound incremental memory. No implicit approvals or model calls."""
from copy import deepcopy
from dataclasses import asdict
from hashlib import sha256
import json
from uuid import uuid4
from sqlalchemy import select, func, or_, and_

from ainovel.agents.memory_first import MemoryPatch, StoredMemory, render_digest, is_memory_patch
from ainovel.agents.memory_evidence import MemoryEvidenceError, match_quote
from ainovel.models import (WorkflowPromptSnapshot, WorkflowStep, WorkflowArtifact, GenerationWorkflow,
                            StoryMemoryEntry, Chapter, WritingBatch, AuditEvent)


def policy(session, workflow_id):
    snapshot=session.scalar(select(WorkflowPromptSnapshot).where(WorkflowPromptSnapshot.workflow_id==workflow_id,
        WorkflowPromptSnapshot.role=='chapter_summarizer'))
    return snapshot.parameters if snapshot and snapshot.parameters.get('memory_first_v1') is True else None


class MemoryFirstService:
    def __init__(self,session): self.session=session

    def identity(self,project_id,module,subject,entity_id=None):
        if module!='CHARACTERS':
            if entity_id: raise MemoryEvidenceError('entity_module')
            return None
        from ainovel.models import CharacterEntity
        matches=self.session.scalars(select(CharacterEntity.id).where(CharacterEntity.project_id==project_id,
            CharacterEntity.name==subject)).all()
        if entity_id:
            if entity_id not in matches: raise MemoryEvidenceError('entity_mismatch')
            return entity_id
        if len(matches)>1: raise MemoryEvidenceError('entity_ambiguous')
        return matches[0] if matches else None

    def install(self,w,digest_enabled=True):
        if type(digest_enabled) is not bool: raise ValueError('digest preference must be boolean')
        if not self.session.scalar(select(WorkflowPromptSnapshot.id).where(
                WorkflowPromptSnapshot.workflow_id==w.id,WorkflowPromptSnapshot.role=='chapter_summarizer')):
            raise ValueError('summary snapshot missing')
        for snapshot in self.session.scalars(select(WorkflowPromptSnapshot).where(WorkflowPromptSnapshot.workflow_id==w.id,
                WorkflowPromptSnapshot.role.in_(('chapter_summarizer','chapter_summarizer_characters')))):
            snapshot.parameters={**snapshot.parameters,
                                 'memory_first_v1':True,'digest_enabled':digest_enabled}
        self.session.flush()

    def enable(self,workflow_id,revision,actor,*,digest_enabled=True):
        from ainovel.services.partial_approval import PartialApprovalService
        try:
            w=PartialApprovalService(self.session)._lock(workflow_id,revision,actor,allow_segment=True)
            if self.session.scalar(select(WorkflowStep.id).where(WorkflowStep.workflow_id==w.id,
                    (WorkflowStep.lease_owner.is_not(None)|WorkflowStep.lease_expires_at.is_not(None)))):
                raise ValueError('unfinished model lease')
            self.install(w,digest_enabled); w.revision+=1
            self.session.add(AuditEvent(id=str(uuid4()),project_id=w.project_id,entity_type='workflow',entity_id=w.id,
                action='memory_first_enabled',actor=actor,details={'digest_enabled':digest_enabled,'output_limit':w.summarizer_output_tokens}))
            self.session.commit();return w
        except Exception:
            self.session.rollback();raise

    def body(self,workflow_id,ordinal):
        row=self.session.scalar(select(WorkflowArtifact).join(WorkflowStep,WorkflowStep.active_artifact_id==WorkflowArtifact.id)
            .where(WorkflowArtifact.workflow_id==workflow_id,WorkflowArtifact.ordinal==ordinal,
                   WorkflowArtifact.kind=='chapter_draft',WorkflowStep.status=='COMPLETED'))
        if not row or row.text_content!=row.payload.get('body') or sha256(row.text_content.encode()).hexdigest()!=row.content_hash:
            raise MemoryEvidenceError('body_unavailable')
        return row

    def materialize(self,workflow_id,ordinal,patch,*,author_names=None):
        from ainovel.services.character_memory import character_snapshot
        settings=policy(self.session,workflow_id)
        if not settings: raise MemoryEvidenceError('policy_disabled')
        patch=MemoryPatch.model_validate(patch.model_dump() if isinstance(patch,MemoryPatch) else patch)
        project_id=self.session.get(GenerationWorkflow,workflow_id).project_id
        body=self.body(workflow_id,ordinal); observations={};name_changes=[]
        for index,item in enumerate(patch.changes):
            try:
                item.entity_id=self.identity(project_id,item.module,item.subject,item.entity_id)
                start,item.quote=match_quote(body.text_content,item.quote)
                from ainovel.services.character_names import NAME_FIELDS,explicit_name
                if item.module=='CHARACTERS' and item.field in NAME_FIELDS:
                    # A nickname assertion itself needs provenance, even when
                    # both names happen to occur in the same sentence.
                    direct_short=('·' in item.subject and item.value in item.subject.split('·')
                        and item.subject in item.quote)
                    if not explicit_name(item.subject,item.value,item.quote) and not direct_short:
                        from ainovel.services.character_names import resolve_name
                        if resolve_name(self.session,workflow_id,ordinal,item.subject,item.quote)!=item.value:
                            raise MemoryEvidenceError('name_relation_unproven')
                if item.module=='CHARACTERS' and item.subject not in item.quote:
                    name=(author_names or {}).get(index,'')
                    if not name:
                        from ainovel.services.character_names import resolve_name,NAME_FIELDS
                        name=resolve_name(self.session,workflow_id,ordinal,item.subject,item.quote,patch=patch.changes)
                        if name and name in item.subject.split('·') and item.field not in NAME_FIELDS and not any(
                                c.subject==item.subject and c.field=='short_name' for c in patch.changes+name_changes):
                            from ainovel.agents.memory_first import MemoryChange
                            name_changes.append(MemoryChange(module='CHARACTERS',subject=item.subject,field='short_name',
                                value=name,quote=item.quote,active=True,entity_id=item.entity_id))
                    if not name or len(name)<2 or name not in item.quote:
                        raise MemoryEvidenceError('subject_not_in_quote')
            except MemoryEvidenceError as error:
                raise MemoryEvidenceError(error.code,index) from None
            if item.module=='CHARACTERS':
                identity=item.entity_id or item.subject
                if character_snapshot(self.session,workflow_id) and identity not in observations:
                    observations[identity]={'observation_key':sha256(identity.encode()).hexdigest()[:16],
                        'name':item.subject,'identity':'','entity_id':item.entity_id,'evidence':[{
                            'source_type':'chapter_draft','source_id':body.id,'source_version':body.content_hash,
                            'content_hash':body.content_hash,'field_path':'/body','start':start,
                            'end':start+len(item.quote),'quote':item.quote}]}
        patch.changes.extend(name_changes[:max(0,24-len(patch.changes))])
        return StoredMemory(summary=render_digest(patch,settings.get('digest_enabled',True)),
            state_delta={'_memory_version':1,**patch.model_dump()},character_observations=list(observations.values()))

    def save_recovery(self,step,attempt_id,payload,issue):
        """Keep one bounded working draft per step, inside the failure transaction."""
        from ainovel.agents.memory_evidence import safe_issue
        try:
            patch=MemoryPatch.model_validate(payload)
            body=self.body(step.workflow_id,step.ordinal)
        except ValueError:
            return  # Failure accounting must still be committed if no valid draft exists.
        data={'attempt_id':attempt_id,'body_hash':body.content_hash,
              'patch':patch.model_dump(mode='json'),'issue':safe_issue(issue)}
        row=self.session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.step_id==step.id,
            WorkflowArtifact.kind=='memory_patch_recovery'))
        if row is None:
            row=WorkflowArtifact(id=str(uuid4()),workflow_id=step.workflow_id,step_id=step.id,
                kind='memory_patch_recovery',ordinal=step.ordinal)
            self.session.add(row)
        row.payload=data;row.text_content=None
        row.content_hash=sha256(json.dumps(data,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
        # Never set active_artifact_id or index this failed result as story context.

    def recovery(self,workflow_id,ordinal,*,claimed=False,completed=False):
        from ainovel.models import ModelAttempt
        from ainovel.agents.memory_evidence import issue_detail
        if completed and not self.recovery_report(workflow_id,ordinal):return None
        row=self.session.scalar(select(WorkflowArtifact).join(WorkflowStep,WorkflowStep.id==WorkflowArtifact.step_id)
            .where(WorkflowArtifact.workflow_id==workflow_id,WorkflowArtifact.ordinal==ordinal,
                WorkflowArtifact.kind=='memory_patch_recovery',
                WorkflowStep.status.notin_(('RUNNING',) if completed else (('COMPLETED',) if claimed else ('RUNNING','COMPLETED')))))
        if not row: return None
        data=row.payload
        if row.content_hash!=sha256(json.dumps(data,ensure_ascii=False,sort_keys=True).encode()).hexdigest(): return None
        attempt=self.session.get(ModelAttempt,data.get('attempt_id'))
        step=self.session.get(WorkflowStep,row.step_id)
        if (not attempt or attempt.step_id!=step.id or attempt.status!='FAILED'
                or attempt.attempt_number!=step.attempt_count or not attempt.error_detail): return None
        try:
            if data.get('body_hash')!=self.body(workflow_id,ordinal).content_hash: return None
            patch=MemoryPatch.model_validate(data.get('patch'))
        except ValueError:
            return None
        return {**data,'detail':issue_detail(data.get('issue')),
                'changes_json':json.dumps(patch.model_dump(mode='json')['changes'],ensure_ascii=False,indent=2)}

    def local_recovery(self,workflow_id,ordinal,*,claimed=False):
        """Reuse only verifiable saved facts; uncertain facts stay outside story memory."""
        from ainovel.services.creation_first import enabled,chapter_conflicts
        if not enabled(self.session,workflow_id):raise ValueError('creation-first policy required')
        saved=self.recovery(workflow_id,ordinal,claimed=claimed)
        if not saved:raise ValueError('saved result unavailable')
        changes=[];pending=[];repaired=[]
        conflicts=chapter_conflicts(self.session,workflow_id,ordinal)
        disputed={name for c in conflicts for name in c.get('subjects',[])}
        for index,change in enumerate(saved['patch']['changes']):
            if conflicts and (not disputed or change['subject'] in disputed):
                pending.append({'index':index,'change':deepcopy(change),'issue':{'code':'plot_conflict','index':index}})
                continue
            try:
                checked=self.materialize(workflow_id,ordinal,{'changes':[change]})
            except MemoryEvidenceError as error:
                if error.code not in {'quote_not_found','quote_ambiguous','subject_not_in_quote',
                                      'entity_mismatch','entity_ambiguous','entity_module','name_relation_unproven'}:raise
                pending.append({'index':index,'change':deepcopy(change),'issue':error.issue})
                continue
            value=checked.state_delta['changes'][0]
            if value['quote']!=change['quote']:repaired.append(index)
            changes.append(value)
        # No importance labels are invented for legacy results. This is evidence
        # recovery, not approval or retroactive classification of the old chapter.
        result=self.materialize(workflow_id,ordinal,{'changes':changes})
        result.summary=''  # structured changes are sufficient; no duplicate digest
        return saved,result,{'pending':pending,'repaired_indices':repaired,'accepted_count':len(changes),
            'name_bindings':[{'name':c['subject'],'short_name':c['value']} for c in result.state_delta['changes']
                if c['module']=='CHARACTERS' and c['field']=='short_name']}

    def record_recovery(self,w,ordinal,artifact,saved,report):
        data={**report,'source_attempt_id':saved['attempt_id'],'body_hash':saved['body_hash'],
              'summary_id':artifact.id,'model_calls_added':0}
        self.session.add(WorkflowArtifact(id=str(uuid4()),workflow_id=w.id,step_id=artifact.step_id,
            kind='memory_recovery_report',ordinal=ordinal,payload=data,
            content_hash=sha256(json.dumps(data,ensure_ascii=False,sort_keys=True).encode()).hexdigest()))
        self.session.add(AuditEvent(id=str(uuid4()),project_id=w.project_id,entity_type='workflow',entity_id=w.id,
            action='legacy_memory_recovered_locally',actor='system',details={
                'ordinal':ordinal,'source_attempt_id':saved['attempt_id'],'accepted_count':report['accepted_count'],
                'pending_count':len(report['pending']),'repaired_indices':report['repaired_indices'],'model_calls_added':0}))

    def recovery_report(self,workflow_id,ordinal):
        rows=self.session.scalars(select(WorkflowArtifact).join(WorkflowStep,WorkflowStep.id==WorkflowArtifact.step_id)
            .where(WorkflowArtifact.workflow_id==workflow_id,WorkflowArtifact.ordinal==ordinal,
                WorkflowArtifact.kind=='memory_recovery_report',WorkflowStep.status=='COMPLETED')
            .order_by(WorkflowArtifact.created_at.desc(),WorkflowArtifact.id.desc()))
        for row in rows:
            step=self.session.get(WorkflowStep,row.step_id)
            if row.content_hash!=sha256(json.dumps(row.payload,ensure_ascii=False,sort_keys=True).encode()).hexdigest():continue
            if (step.active_artifact_id==row.payload.get('summary_id')
                    and self.body(workflow_id,ordinal).content_hash==row.payload.get('body_hash')):
                return row.payload
        return None

    def recover_creation_first(self,workflow_id,ordinal,expected_revision,attempt_id):
        from ainovel.services.partial_approval import PartialApprovalService
        saved=self.recovery(workflow_id,ordinal)
        if not saved or saved['attempt_id']!=attempt_id:raise ValueError('stale saved response')
        return PartialApprovalService(self.session).confirm_summary(workflow_id,ordinal,expected_revision,
            saved['body_hash'],'',{'_memory_version':1,**saved['patch']},'system',
            _recovery_attempt_id=attempt_id,_local_recovery=True)

    def recover_saved(self,workflow_id,ordinal,expected_revision,attempt_id):
        """Revalidate the saved response locally; never retry or approve the story."""
        from ainovel.services.partial_approval import PartialApprovalService
        saved=self.recovery(workflow_id,ordinal)
        if not saved or saved['attempt_id']!=attempt_id:
            raise ValueError('saved response is unavailable or changed')
        return PartialApprovalService(self.session).confirm_summary(
            workflow_id,ordinal,expected_revision,saved['body_hash'],'',
            {'_memory_version':1,**saved['patch']},'system',_recovery_attempt_id=attempt_id)

    def request_payload(self,workflow,step,chapter_plan):
        body=self.body(workflow.id,step.ordinal)
        official,pending=self.context_state(workflow,step.ordinal,body.text_content+' '+chapter_plan['goal'])
        return {'chapter':{'title':body.payload['title'],'body':body.text_content},
                'chapter_goal':chapter_plan['goal'],
                'active_memory':official,'candidate_state':pending}

    def chapter_number(self,workflow,ordinal):
        from ainovel.models import NovelProject, StageWorkflowNode
        from ainovel.services.partial_approval import approved_through
        node=self.session.scalar(select(StageWorkflowNode).where(StageWorkflowNode.workflow_id==workflow.id,
            StageWorkflowNode.ordinal==ordinal))
        return node.book_ordinal if node else self.session.get(NovelProject,workflow.project_id).next_official_chapter_number-approved_through(self.session,workflow.id)+ordinal-1

    def build_request(self,workflow,step,chapter_plan,capabilities,timeout,*,enforce=True):
        from ainovel.agents.memory_first import MEMORY_PROMPT
        from ainovel.context import effective_input_capacity, ConservativeEstimator, RequiredContextOverflow
        from ainovel.providers.contracts import ModelRequest
        snapshot=self.session.scalar(select(WorkflowPromptSnapshot).where(WorkflowPromptSnapshot.workflow_id==workflow.id,
            WorkflowPromptSnapshot.role=='chapter_summarizer'))
        from ainovel.services.output_capacity import step_output
        output=step_output(self.session,workflow,step,min(workflow.summarizer_output_tokens,snapshot.parameters['max_output_tokens']),
                           model_limit=capabilities.max_output_tokens,strict=enforce)
        try:
            capacity=effective_input_capacity(snapshot.parameters['max_input_tokens'],capabilities.context_window,output)
        except ValueError:
            raise RequiredContextOverflow('provider_capacity',snapshot.parameters['max_input_tokens'],0) from None
        request=ModelRequest(workflow.model_name,MEMORY_PROMPT,self.request_payload(workflow,step,chapter_plan),
            MemoryPatch.model_json_schema(),capacity,output,timeout,{
                'agent_role':'chapter_summarizer','schema_name':'MemoryPatch','workflow_id':workflow.id,
                'step_id':step.id,'ordinal':str(step.ordinal),'round':str(step.position),
                'attempt':str(step.attempt_count+1),'generation_version':str(workflow.generation_version)})
        estimated=ConservativeEstimator().estimate(json.dumps(asdict(request),ensure_ascii=False))
        if enforce and estimated>capacity: raise RequiredContextOverflow('memory_patch_input',estimated,capacity)
        return request

    def candidate_state(self,workflow_id,ordinal):
        state={}
        project_id=self.session.get(GenerationWorkflow,workflow_id).project_id
        from ainovel.services.partial_approval import approved_through
        submitted=approved_through(self.session,workflow_id)
        rows=self.session.scalars(select(WorkflowArtifact).join(WorkflowStep,WorkflowStep.active_artifact_id==WorkflowArtifact.id)
            .where(WorkflowArtifact.workflow_id==workflow_id,WorkflowArtifact.kind=='chapter_summary_delta',
                   WorkflowArtifact.ordinal>submitted,WorkflowArtifact.ordinal<ordinal,
                   WorkflowStep.status=='COMPLETED').order_by(WorkflowArtifact.ordinal)).all()
        for row in rows:
            if not is_memory_patch(row.payload.get('state_delta')): continue
            for change in StoredMemory.model_validate(row.payload).state_delta['changes']:
                change['entity_id']=self.identity(project_id,change['module'],change['subject'],change.get('entity_id'))
                key=(change['module'],change.get('entity_id') or change['subject'],change['field'])
                state[key]={k:change.get(k) for k in ('module','subject','field','value','active','entity_id')}
        return list(state.values())  # Tombstones override previously active canonical fields.

    def context_state(self,workflow,ordinal,query):
        try:
            pending=self.candidate_state(workflow.id,ordinal)
            changed={(v['module'],v.get('entity_id') or v['subject'],v['field']) for v in pending}
            official=[v for v in self.active(workflow.project_id,query,before=self.chapter_number(workflow,ordinal))
                      if (v['module'],v.get('entity_id') or v['subject'],v['field']) not in changed]
        except MemoryEvidenceError:
            from ainovel.services.scoped_context import MemoryContextBlocked
            raise MemoryContextBlocked(['人物记忆归属不明确；请在人物候选中确认所属角色，或在已完成章节审阅页人工补齐人物标识。']) from None
        return official,pending

    def active(self,project_id,query='',*,before=None):
        from ainovel.models import CharacterEntity
        from ainovel.services.character_names import NAME_FIELDS

        entry = StoryMemoryEntry
        module = func.json_extract(entry.text, '$.module')
        subject = func.json_extract(entry.text, '$.subject')
        value = func.json_extract(entry.text, '$.value')
        eligible = select(entry).where(
            entry.project_id == project_id, entry.source_key.like('mf:%'), entry.state_scope == 'official',
        )
        if before is None:
            eligible = eligible.where(entry.reveal_from.is_(None), entry.effective_until.is_(None))
        else:
            eligible = eligible.where(
                entry.effective_from <= before,
                or_(entry.effective_until.is_(None), entry.effective_until >= before),
                or_(entry.reveal_from.is_(None), entry.reveal_from <= before),
            )
        aliases = {}
        if query:
            for row in self.session.scalars(eligible.where(
                module == 'CHARACTERS', func.json_extract(entry.text, '$.field').in_(NAME_FIELDS),
                func.json_extract(entry.text, '$.active') == 1,
                func.length(value) >= 2, func.instr(query, value) > 0,
            )):
                data = json.loads(row.text)
                aliases.setdefault(data['value'], {}).setdefault((data['subject'], data.get('entity_id')), row)
        names = set(aliases) | {owner for owners in aliases.values() for owner, _ in owners}
        registered = {}
        if names:
            for name, ident in self.session.execute(select(CharacterEntity.name, CharacterEntity.id).where(
                CharacterEntity.project_id == project_id, CharacterEntity.name.in_(names),
            )):
                registered.setdefault(name, []).append(ident)
        resolved = {}
        matching_names = set()
        for alias, owners in aliases.items():
            if alias in registered:
                continue
            canonical = {}
            for (owner, stored_id), row in owners.items():
                ids = registered.get(owner, ())
                if not stored_id and len(ids) > 1:
                    break
                canonical[(owner, stored_id or (ids[0] if ids else None))] = row
            else:
                if len(canonical) != 1:
                    continue
                (owner, _), row = next(iter(canonical.items()))
                data = self._validated_active_value(project_id, row)
                resolved[row.id] = data
                if len(registered.get(owner, ())) <= 1:
                    matching_names.add(owner)
        matching_ids = {data['entity_id'] for data in resolved.values() if data['entity_id']}
        entity = func.json_extract(entry.text, '$.entity_id')
        rows = self.session.scalars(eligible.where(or_(
            module.in_(('GLOBAL_STATE', 'WORLD_RULES')),
            func.instr(query, subject) > 0,
            and_(module == 'CHARACTERS', or_(entity.in_(matching_ids),
                                           and_(entity.is_(None), subject.in_(matching_names)))),
        )).order_by(entry.source_key)).all()
        return [resolved.get(row.id) or self._validated_active_value(project_id, row) for row in rows]

    def _validated_active_value(self, project_id, row):
        value = json.loads(row.text)
        value['entity_id'] = self.identity(project_id, value['module'], value['subject'], value.get('entity_id'))
        ref = row.source_refs[0]
        chapter = self.session.get(Chapter, ref['source_id'])
        if (not chapter or chapter.project_id != project_id or chapter.status not in ('official', 'published')
                or sha256(chapter.body.encode()).hexdigest() != ref['content_hash']):
            from ainovel.services.scoped_context import MemoryContextBlocked
            raise MemoryContextBlocked(['记忆依据的已批准正文发生变化；请返回已审核正文核对修订并重新审阅采用，再继续创作。'])
        return {**value, 'source_chapter': chapter.official_chapter_number}

    def promote_batch(self,batch_id):
        batch=self.session.get(WritingBatch,batch_id)
        if not batch or batch.status!='approved': raise ValueError('memory requires author-approved batch')
        self.session.flush()
        chapters=self.session.scalars(select(Chapter).where(Chapter.batch_id==batch_id).order_by(Chapter.official_chapter_number)).all()
        for chapter in chapters:
            if not is_memory_patch(chapter.state_delta): continue
            if chapter.status not in ('official','published') or not chapter.official_chapter_number:
                raise ValueError('memory requires an official chapter')
            patch=MemoryPatch.model_validate({'changes':chapter.state_delta['changes']})
            for item in patch.changes:
                if item.quote not in chapter.body: raise ValueError('approved memory evidence changed')
                item.entity_id=self.identity(batch.project_id,item.module,item.subject,item.entity_id)
                key='mf:'+sha256(json.dumps([item.module,item.entity_id or item.subject,item.field],ensure_ascii=False).encode()).hexdigest()
                rows=self.session.scalars(select(StoryMemoryEntry).where(StoryMemoryEntry.project_id==batch.project_id,
                    StoryMemoryEntry.source_key==key)).all()
                if len(rows)>1: raise ValueError('ambiguous canonical memory key')
                row=rows[0] if rows else None
                if item.entity_id:
                    old_key='mf:'+sha256(json.dumps([item.module,item.subject,item.field],ensure_ascii=False).encode()).hexdigest()
                    old=self.session.scalar(select(StoryMemoryEntry).where(StoryMemoryEntry.project_id==batch.project_id,
                        StoryMemoryEntry.source_key==old_key))
                    if old:
                        # A unique existing card resolves a previously name-only field.
                        # Ambiguous old identity is deliberately not guessed.
                        if self.identity(batch.project_id,item.module,item.subject)!=item.entity_id or row:
                            raise ValueError('old character memory identity needs author reconciliation')
                        old.source_key=key;row=old
                if row and row.effective_from>chapter.official_chapter_number+1: continue  # Older approval replay cannot overwrite current state.
                values={k:getattr(item,k) for k in ('module','subject','field','value','active','entity_id')}
                ref={'project_id':batch.project_id,'source_type':'official_chapter','source_id':chapter.id,
                     'source_version':str(chapter.revision),'content_hash':sha256(chapter.body.encode()).hexdigest(),'field_path':'/body'}
                if not row:
                    row=StoryMemoryEntry(id=str(uuid4()),project_id=batch.project_id,source_key=key,kind='fact',scope='global',
                        text='',source_refs=[],entity_ids=[],point_ids=[],effective_from=1,audience='narratable',state_scope='official')
                    self.session.add(row)
                row.text=json.dumps(values,ensure_ascii=False,separators=(',',':'))
                row.source_refs=[ref];row.state_scope='official' if item.active else 'archive'
                row.effective_from=chapter.official_chapter_number+1
            # Sessions disable autoflush. The next chapter must see this chapter's
            # field updates inside the same approval transaction.
            self.session.flush()
        self.session.flush()

    def search_passages(self,project_id,query,limit=3):
        # Explicit lookup only. Candidate/failed text can never enter this result.
        if not isinstance(query,str) or not 2<=len(query.strip())<=100: raise ValueError('search needs 2–100 characters')
        query=query.strip();limit=max(1,min(3,limit))
        rows=self.session.execute(select(Chapter.id,Chapter.title,Chapter.body,Chapter.official_chapter_number)
            .join(WritingBatch,WritingBatch.id==Chapter.batch_id).where(Chapter.project_id==project_id,
                WritingBatch.status=='approved',Chapter.status.in_(('official','published')),
                Chapter.body.contains(query,autoescape=True)).order_by(Chapter.official_chapter_number.desc()).limit(limit))
        return [{'chapter_id':r.id,'title':r.title,'number':r.official_chapter_number,
                 'excerpt':r.body[max(0,r.body.find(query)-140):r.body.find(query)+len(query)+200]} for r in rows]
