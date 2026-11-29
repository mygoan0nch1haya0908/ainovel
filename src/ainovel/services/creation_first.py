"""Versioned creation-first policy; local work never invents model usage."""
from copy import deepcopy
from dataclasses import replace, asdict
from hashlib import sha256
import json
import re
from uuid import uuid4
from sqlalchemy import select, update, func, true, or_
from ainovel.models import (GenerationWorkflow,WorkflowStep,WorkflowArtifact,WorkflowPromptSnapshot,
                            ChapterDraftRepair,AuditEvent,NovelProject,Chapter,WritingBatch,StoryMemoryEntry)
from ainovel.agents.creation_first import (CreativeDraft,LightReview,MemoryCandidate,select_memory,
    needs_author,WRITER_INSTRUCTION,REVIEW_INSTRUCTION)
from ainovel.services.memory_first import MemoryFirstService

KEY='creation_first_v1'


def enabled(session,workflow_id):
    row=session.scalar(select(WorkflowPromptSnapshot).where(WorkflowPromptSnapshot.workflow_id==workflow_id,
        WorkflowPromptSnapshot.role=='chapter_writer'))
    return bool(row and row.parameters.get(KEY))


def install(session,workflow_id):
    w=session.get(GenerationWorkflow,workflow_id)
    if not w or w.generation_version!=2: raise ValueError('creation first requires v2 chapters')
    snapshot=session.scalar(select(WorkflowPromptSnapshot).where(WorkflowPromptSnapshot.workflow_id==w.id,
        WorkflowPromptSnapshot.role=='chapter_writer'))
    snapshot.parameters={**snapshot.parameters,KEY:True}
    MemoryFirstService(session).install(w,False)
    from ainovel.services.character_memory import CharacterMemoryService
    CharacterMemoryService(session).install_snapshot(w.id)
    session.flush()


def enable(session,workflow_id,revision):
    from ainovel.services.partial_approval import PartialApprovalService
    try:
        w=PartialApprovalService(session)._lock(workflow_id,revision,'author')
        if session.scalar(select(WorkflowStep.id).where(WorkflowStep.workflow_id==w.id,
                or_(WorkflowStep.lease_owner.is_not(None),WorkflowStep.lease_expires_at.is_not(None))).limit(1)):
            raise ValueError('unfinished local or model lease')
        install(session,w.id);w.revision+=1
        session.add(AuditEvent(id=str(uuid4()),project_id=w.project_id,entity_type='workflow',entity_id=w.id,
            action='creation_first_enabled',actor='author',details={'batch_approval_retained':True}))
        session.commit()
    except Exception: session.rollback();raise


def canonical_fixes(session,w,query,ordinal=None):
    """Only official, source-verified exact fields; no fuzzy global rename."""
    from ainovel.models import CharacterEntity
    typos={}
    alias_rows=list(session.scalars(select(StoryMemoryEntry).where(StoryMemoryEntry.project_id==w.project_id,
        StoryMemoryEntry.source_key.like('mf:%'),StoryMemoryEntry.state_scope=='official',
        func.json_extract(StoryMemoryEntry.text,'$.field').in_(('alias','别名','简称')),
        func.length(func.json_extract(StoryMemoryEntry.text,'$.value'))>=2,
        func.instr(query,func.json_extract(StoryMemoryEntry.text,'$.value'))>0)))
    aliases={}
    for row in alias_rows:
        item=json.loads(row.text)
        aliases.setdefault(item['value'],set()).add(item['subject'])
    # A single changed character in a full dotted name is a bounded hint, never
    # a blanket similarity merge. Shared surnames or an existing old name veto it.
    for old in set(re.findall(r'[\u3400-\u9fff]{1,8}·[\u3400-\u9fff]{2,12}',query)):
        suffix=old.split('·',1)[1]
        names=list(session.scalars(select(CharacterEntity.name).where(CharacterEntity.project_id==w.project_id,
            CharacterEntity.name.endswith('·'+suffix,autoescape=True)).limit(3)))
        if len(names)!=1 or names[0]==old:continue
        new=names[0];old=old[-len(new):]
        if len(new)==len(old) and sum(a!=b for a,b in zip(old,new))==1:typos[new]=old
    memory=MemoryFirstService(session)
    alias_subjects={subject for names in aliases.values() if len(names)==1 for subject in names}
    values=memory.active(w.project_id,query+' '+' '.join(set(typos)|alias_subjects),
        before=memory.chapter_number(w,ordinal) if ordinal else None)
    result=[]
    for value in values:
        if not value.get('active',True):continue
        key='mf:'+sha256(json.dumps([value['module'],value.get('entity_id') or value['subject'],value['field']],ensure_ascii=False).encode()).hexdigest()
        if value['module']=='CHARACTERS' and value['subject'] in typos:
            result.append({'source_key':key,'subject':value['subject'],'value':value['subject'],
                'field':'name','unique_typo':typos[value['subject']]})
        elif value['field'] in ('alias','别名','简称') and aliases.get(value['value'])=={value['subject']}:
            # An alias that is another registered person's canonical name is
            # ambiguous, even when a single alias record happens to match.
            if session.scalar(select(CharacterEntity.id).where(CharacterEntity.project_id==w.project_id,
                    CharacterEntity.name==value['value'],CharacterEntity.name!=value['subject']).limit(1)):continue
            result.append({'source_key':key,'subject':value['subject'],'value':value['subject'],
                'field':'name','canonical_alias':value['value']})
    return result


def adapt_request(session,request,step):
    if not enabled(session,step.workflow_id):return request
    w=session.get(GenerationWorkflow,step.workflow_id)
    payload=deepcopy(request.input_payload)
    decisions=[{'decision':item['note'],'intentional':item['status']=='INTENTIONAL'}
        for ordinal,item in effective_decisions(session,w.id)]
    if decisions:payload['author_decisions']=decisions
    if step.kind=='WRITING':
        prompt=request.system_prompt+'\n'+WRITER_INSTRUCTION;schema=CreativeDraft.model_json_schema()
    elif step.kind=='VALIDATING_CHAPTER':
        prompt=REVIEW_INSTRUCTION;schema=LightReview.model_json_schema()
        body=payload.get('draft',{}).get('body','')
        memory=MemoryFirstService(session)
        payload['active_memory'],payload['candidate_state']=memory.context_state(w,step.ordinal,body)
        payload['canonical_fixes']=canonical_fixes(session,w,body,step.ordinal)
        payload['recent_end_states']=[]
        for a in session.scalars(select(WorkflowArtifact).join(WorkflowStep,WorkflowStep.active_artifact_id==WorkflowArtifact.id)
                .where(WorkflowArtifact.workflow_id==w.id,WorkflowArtifact.kind=='chapter_summary_delta',
                    WorkflowArtifact.ordinal<step.ordinal,WorkflowStep.status=='COMPLETED')
                .order_by(WorkflowArtifact.ordinal.desc()).limit(2)):
            payload['recent_end_states'].append(a.payload['summary'])
    elif step.kind=='REVIEWING':
        prompt=request.system_prompt+'\n尊重 author_decisions 中的作者决定，有意伏笔不按普通矛盾反复驳回。'
        schema=request.output_schema
    else:return request
    result=replace(request,system_prompt=prompt,output_schema=schema,input_payload=payload)
    from ainovel.context import ConservativeEstimator,RequiredContextOverflow
    size=ConservativeEstimator().estimate(json.dumps(asdict(result),ensure_ascii=False))
    if size>result.max_input_tokens:raise RequiredContextOverflow('creation_first_request',size,result.max_input_tokens)
    return result


def light_request(session,orchestrator,step):
    """No full outline, retrieval history or whole memory packet for coverage."""
    from ainovel.services.workflows import WorkflowService
    from ainovel.context import effective_input_capacity, RequiredContextOverflow
    w=session.get(GenerationWorkflow,step.workflow_id)
    payload=orchestrator._base_task_payload(session,w,step)
    snapshot=session.scalar(select(WorkflowPromptSnapshot).where(WorkflowPromptSnapshot.workflow_id==w.id,
        WorkflowPromptSnapshot.role=='chapter_coverage_reviewer'))
    capabilities=orchestrator._provider(step).capabilities(w.model_name)
    input_limit,output_limit=WorkflowService(session)._step_token_budget(w,step,capabilities=capabilities)
    try:capacity=effective_input_capacity(input_limit,capabilities.context_window,output_limit)
    except ValueError:raise RequiredContextOverflow('provider_capacity',input_limit,0) from None
    # Global hard rules only. Scoped prose, past attempts and full roadmap are
    # intentionally absent. Existing source hashes are still verified.
    from ainovel.agents.memory_contracts import SourceRef
    from ainovel.services.story_memory import StoryMemoryService
    rules=[]
    for row in session.scalars(select(StoryMemoryEntry).where(StoryMemoryEntry.project_id==w.project_id,
            StoryMemoryEntry.state_scope=='official',StoryMemoryEntry.kind=='rule',
            ~StoryMemoryEntry.source_key.like('mf:%'))):
        number=MemoryFirstService(session).chapter_number(w,step.ordinal)
        if row.effective_from>number or (row.effective_until is not None and row.effective_until<number):continue
        StoryMemoryService(session).validate_refs([SourceRef.model_validate(r) for r in row.source_refs])
        rules.append(row.text)
    payload['world_rules']=rules
    from ainovel.services.scoped_context import active_policy, MemoryContextBlocked
    from ainovel.models import MemoryCardVersion,CharacterEntity
    from ainovel.services.story_memory import digest
    policy=active_policy(session,w.id)
    if policy:
        card=session.get(MemoryCardVersion,policy.card_id)
        if (not card or card.status!='APPROVED' or card.project_id!=w.project_id
                or policy.source_versions.get('card_hash')!=digest(card.entries)):
            raise MemoryContextBlocked(['固定约束卡已变化，请在小说记忆页确认最新版本。'])
        body=payload['draft']['body']
        entity_ids=set(session.scalars(select(CharacterEntity.id).where(CharacterEntity.project_id==w.project_id,
            func.instr(body,CharacterEntity.name)>0)))
        from ainovel.services.character_memory import CharacterMemoryService
        points=set(CharacterMemoryService(session).point_scope(w.id,step.ordinal,include_dependencies=True))
        relevant=[]
        for entry in card.entries:
            if not (entry.get('scope')=='global' or entry.get('kind')=='rule' or entity_ids.intersection(entry.get('entity_ids',[]))
                    or points.intersection(StoryMemoryService(session).qualify_points(w.project_id,entry.get('point_ids',[])))):continue
            StoryMemoryService(session).validate_refs([SourceRef.model_validate(r) for r in entry['source_refs']])
            relevant.append({'text':entry['text'],'audience':entry.get('audience','author_only')})
        payload['relevant_settings']=relevant
    else:
        # Without an author-approved condensed card there is no reliable local
        # way to drop arbitrary constitution fields while preserving hard rules.
        from ainovel.models import ConstitutionVersion
        project=session.get(NovelProject,w.project_id)
        constitution=session.get(ConstitutionVersion,project.current_constitution_version_id)
        if not constitution or not constitution.author_approved:
            raise MemoryContextBlocked(['缺少已确认的小说设定，请返回项目确认。'])
        payload['world_rules'].append(deepcopy(constitution.content))
        from ainovel.models import OutlineNode,OutlineVersion
        outline=session.get(OutlineVersion,w.base_outline_version_id)
        if not outline or outline.project_id!=w.project_id or outline.status!='official':
            raise MemoryContextBlocked(['已确认大纲版本已变化，请返回项目核对。'])
        for node in session.scalars(select(OutlineNode).where(OutlineNode.outline_version_id==outline.id,
                or_(OutlineNode.author_locked.is_(True),OutlineNode.kind.in_(
                    ('core_prohibition','world_rule','power_system','author_locked_fact')))).order_by(OutlineNode.order)):
            payload['world_rules'].append({'title':node.title,'facts':deepcopy(node.payload)})
    request=orchestrator._request(w,step,snapshot,payload,capacity,output_limit)
    return adapt_request(session,request,step)


def prepare_review(session,w,step,payload):
    """Called inside completion transaction. Safe local diffs precede promotion."""
    review=LightReview.model_validate(payload)
    writer=session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,
        WorkflowStep.kind=='WRITING',WorkflowStep.ordinal==step.ordinal))
    state=session.scalar(select(ChapterDraftRepair).where(ChapterDraftRepair.writing_step_id==writer.id))
    body=state.latest_payload['body'];old_body=body;before_payload=deepcopy(state.latest_payload)
    sources={v['source_key']:v for v in canonical_fixes(session,w,body,step.ordinal)}
    overridden=[fix for row in session.scalars(select(WorkflowArtifact).where(WorkflowArtifact.workflow_id==w.id,
        WorkflowArtifact.ordinal==step.ordinal,WorkflowArtifact.kind=='creation_adjustments'))
        if row.payload.get('status')=='UNDONE' for fix in row.payload['fixes']]
    applied=[]
    for fix in review.auto_fixes:
        if any(all(old.get(key)==getattr(fix,key) for key in ('old','new','quote')) for old in overridden):continue
        source=sources.get(fix.source_key)
        if (fix.possible_intentional or not source or fix.new!=source['value'] or fix.old==fix.new
                or body.count(fix.quote)!=1 or fix.quote.count(fix.old)!=1):continue
        # Mere co-occurrence of two names does not establish identity. Only the
        # independently verified unique full-name typo may be replaced.
        if fix.old not in (source.get('unique_typo'),source.get('canonical_alias')):continue
        new_quote=fix.quote.replace(fix.old,fix.new,1)
        changed=body.replace(fix.quote,new_quote,1)
        from ainovel.services.counting import count_visible_characters
        if not 4500<=count_visible_characters(changed)<=6000:continue
        body=changed
        applied.append(fix.model_dump())
        for verdict in (review.goal,review.ending_hook):
            if verdict.excerpt and verdict.excerpt not in body and verdict.excerpt in fix.quote:
                amended=verdict.excerpt.replace(fix.old,fix.new,1)
                if amended in new_quote:verdict.excerpt=amended
    if applied:
        from ainovel.services.counting import count_visible_characters
        count=count_visible_characters(body)
        if not 4500<=count<=6000:raise ValueError('automatic edit would break chapter length')
        updated=deepcopy(state.latest_payload);updated['body']=body
        # A correction never silently edits a semantic fact to match the spelling.
        # Candidates whose evidence changed are re-checked by local admission.
        artifact=WorkflowArtifact(id=str(uuid4()),workflow_id=w.id,step_id=writer.id,kind='chapter_work_draft',ordinal=step.ordinal,
            text_content=body,payload=updated,visible_char_count=count,content_hash=sha256(body.encode()).hexdigest())
        session.add(artifact);session.flush();writer.active_artifact_id=artifact.id;writer.revision+=1
        state.latest_payload=updated;state.visible_count=count
        session.add(WorkflowArtifact(id=str(uuid4()),workflow_id=w.id,step_id=step.id,kind='creation_adjustments',ordinal=step.ordinal,
            payload={'fixes':applied,'before_body':old_body,'before_payload':before_payload,
                     'after_hash':artifact.content_hash,'status':'APPLIED'},
            content_hash=sha256(json.dumps(applied,ensure_ascii=False).encode()).hexdigest()))
    return review.model_dump()


def can_finish_locally(session,step):
    if not enabled(session,step.workflow_id):return False
    body=MemoryFirstService(session).body(step.workflow_id,step.ordinal)
    # Reuse a saved legacy response locally when available. A legacy draft
    # without either candidates or a saved response still needs extraction once.
    return body is not None and ('memory_candidates' in body.payload or
        MemoryFirstService(session).recovery(step.workflow_id,step.ordinal,claimed=True) is not None)


def chapter_conflicts(session,workflow_id,ordinal):
    review=session.scalar(select(WorkflowArtifact).join(WorkflowStep,WorkflowStep.id==WorkflowArtifact.step_id)
        .where(WorkflowArtifact.workflow_id==workflow_id,WorkflowArtifact.ordinal==ordinal,
            WorkflowArtifact.kind=='chapter_coverage',WorkflowStep.status=='COMPLETED')
        .order_by(WorkflowArtifact.created_at.desc(),WorkflowArtifact.id.desc()).limit(1))
    return [] if not review else [c for c in review.payload.get('conflicts',[]) if c['level']>=3]


def store_interventions(session,w,step,artifact,body_hash,conflicts):
    previous=[item for ordinal,item in effective_decisions(session,w.id) if ordinal==step.ordinal]
    items=[]
    for c in conflicts:
        if c['level']<4:continue  # Routine uncertainty is handled locally, not an author gate.
        adopted=next((i for i in previous if i['message']==c['message'] and i.get('subjects',[])==c.get('subjects',[])),None)
        items.append(dict(c,status=adopted['status'],note=adopted['note']) if adopted else dict(c,status='OPEN'))
    queue={'items':items,'body_hash':body_hash,'summary_id':artifact.id,'revision':1}
    if items:
        session.add(WorkflowArtifact(id=str(uuid4()),workflow_id=w.id,step_id=step.id,kind='author_intervention',ordinal=step.ordinal,
            payload=queue,content_hash=sha256(json.dumps(queue,sort_keys=True).encode()).hexdigest()))
    return any(c['depends_on_next'] and c['status'] in ('OPEN','DEFERRED') for c in items)


def finish_local_memory(session,claim,worker,now):
    """Finish a claimed summary step from saved candidates; no provider request."""
    from ainovel.services.workflows import WorkflowService
    try:
        session.execute(update(GenerationWorkflow).where(GenerationWorkflow.id==claim.workflow_id)
            .values(revision=GenerationWorkflow.revision))
        session.expire_all()
        step=session.get(WorkflowStep,claim.id);w=session.get(GenerationWorkflow,step.workflow_id)
        project=session.get(NovelProject,w.project_id)
        if (step.kind!='SUMMARIZING' or step.status!='RUNNING' or step.lease_owner!=worker
                or step.revision!=claim.revision or w.current_position!=step.position
                or step.active_artifact_id or not step.lease_expires_at or step.lease_expires_at<=now
                or not project or project.active_workflow_id!=w.id
                or not WorkflowService(session)._inputs_are_current(w,project)):
            raise ValueError('local completion is stale')
        memory=MemoryFirstService(session);body=memory.body(w.id,step.ordinal)
        conflicts=chapter_conflicts(session,w.id,step.ordinal)
        legacy_report=None;legacy_saved=None
        if 'memory_candidates' not in body.payload:
            legacy_saved,result,legacy_report=memory.local_recovery(w.id,step.ordinal,claimed=True)
            decisions=[]
        else:
            raw=body.payload['memory_candidates']
            candidates=[MemoryCandidate.model_validate(c) for c in raw]
            candidates=upgrade_recurring(session,w,step.ordinal,candidates)
            # Disputed facts remain working evidence. They cannot become canonical by
            # merely finishing a chapter; author's decision is kept separately.
            disputed={name for c in conflicts for name in c.get('subjects',[])}
            if conflicts:
                candidates=[c for c in candidates if disputed and c.subject not in disputed]
            admitted=[]
            from ainovel.agents.memory_evidence import MemoryEvidenceError
            for c in candidates:
                try:
                    c.entity_id=memory.identity(w.project_id,c.category,c.subject,c.entity_id)
                    from ainovel.services.character_names import NAME_FIELDS
                    if c.category=='CHARACTERS' and c.field in NAME_FIELDS:
                        memory.materialize(w.id,step.ordinal,{'changes':[dict(module=c.category,subject=c.subject,
                            field=c.field,value=c.fact,quote=c.quote,active=c.active,entity_id=c.entity_id)]})
                except MemoryEvidenceError:
                    conflicts.append(dict(level=3,message=f'“{c.subject}”的角色归属不明确，暂未录入该事实。',
                        subjects=[c.subject],depends_on_next=False,possible_intentional=False))
                    continue
                admitted.append(c)
            candidates=admitted
            official,pending=memory.context_state(w,step.ordinal,body.text_content)
            from ainovel.services.character_names import resolve_name
            from ainovel.agents.memory_first import MemoryChange
            name_records=[MemoryChange(module=c.category,subject=c.subject,field=c.field,value=c.fact,
                quote=c.quote,active=c.active,entity_id=c.entity_id) for c in candidates if c.category=='CHARACTERS'
                and c.field in {'alias','short_name','nickname','别名','简称','昵称'}]
            patch,decisions=select_memory(candidates,body.text_content,official+pending,
                name_resolver=lambda subject,quote:resolve_name(session,w.id,step.ordinal,subject,quote,patch=name_records))
            result=memory.materialize(w.id,step.ordinal,patch)
            from ainovel.context import ConservativeEstimator
            bullets=[]
            for c in patch.changes:
                line=c.subject+'：'+c.value
                if ConservativeEstimator().estimate('\n'.join(bullets+[line]))<=300:bullets.append(line)
            from ainovel.services.memory_first import policy
            result.summary='\n'.join(bullets) if policy(session,w.id).get('digest_enabled',False) else ''
        artifact=WorkflowArtifact(id=str(uuid4()),workflow_id=w.id,step_id=step.id,kind='chapter_summary_delta',ordinal=step.ordinal,
            text_content=result.summary,payload=result.model_dump(mode='json'),content_hash=sha256(result.summary.encode()).hexdigest())
        session.add(artifact);session.flush()
        if legacy_report is not None:memory.record_recovery(w,step.ordinal,artifact,legacy_saved,legacy_report)
        step.active_artifact_id=artifact.id;step.status='COMPLETED';step.lease_owner=None;step.lease_expires_at=None;step.revision+=1
        blocking=store_interventions(session,w,step,artifact,body.content_hash,conflicts)
        from ainovel.services.author_edits import recheck_transition
        transition=recheck_transition(session,w,step)
        if transition:
            w.status,w.current_position,_,_=transition
            if blocking:
                w.status='PAUSED_AUTHOR_CONFIRMATION'
                following=session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,
                    WorkflowStep.position==w.current_position))
                if following and following.status=='PENDING': following.status='PAUSED';following.revision+=1
            w.revision+=1
        else:
            next_step=session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,WorkflowStep.position==step.position+1))
            if not next_step or next_step.status!='PENDING':raise ValueError('next step changed')
            next_step.status='PAUSED' if blocking else 'PENDING'
            next_step.revision+=1
            w.current_position=next_step.position;w.revision+=1
            w.status='PAUSED_AUTHOR_CONFIRMATION' if blocking else ('REVIEWING_BATCH' if next_step.kind=='REVIEWING' else 'GENERATING_CHAPTERS')
        w.last_error_code='author_decision_required' if blocking else None
        w.last_error_detail='存在下一段必须依赖的剧情决定，请在作者介入中心处理。' if blocking else None
        session.add(AuditEvent(id=str(uuid4()),project_id=w.project_id,entity_type='workflow',entity_id=w.id,
            action='important_memory_selected',actor='system',details={'ordinal':step.ordinal,'decisions':decisions,'model_calls_added':0}))
        # Only selected important characters reach the existing candidate library.
        from ainovel.services.character_memory import CharacterMemoryService,character_snapshot
        if character_snapshot(session,w.id):CharacterMemoryService(session).register(artifact.id)
        session.commit();return True
    except Exception:session.rollback();raise


def effective_decisions(session,workflow_id):
    """Accepted decisions remain valid across a recheck of identical body text."""
    result={}
    for row in session.scalars(select(WorkflowArtifact).where(WorkflowArtifact.workflow_id==workflow_id,
            WorkflowArtifact.kind=='author_intervention').order_by(WorkflowArtifact.created_at,WorkflowArtifact.id)):
        state=session.scalar(select(ChapterDraftRepair).join(WorkflowStep,WorkflowStep.id==ChapterDraftRepair.writing_step_id)
            .where(WorkflowStep.workflow_id==workflow_id,WorkflowStep.ordinal==row.ordinal))
        if not state or sha256(state.latest_payload['body'].encode()).hexdigest()!=row.payload['body_hash']:continue
        for item in row.payload['items']:
            if item['status'] in ('INTENTIONAL','RESOLVED'):
                result[(row.ordinal,item['message'],tuple(item.get('subjects',[])))]=(row.ordinal,item)
    return list(result.values())


def interventions(session,workflow_id):
    rows=session.scalars(select(WorkflowArtifact).join(WorkflowStep,WorkflowStep.id==WorkflowArtifact.step_id)
        .where(WorkflowArtifact.workflow_id==workflow_id,WorkflowArtifact.kind=='author_intervention',
            WorkflowStep.status=='COMPLETED').order_by(WorkflowArtifact.ordinal)).all()
    valid=[]
    for row in rows:
        step=session.get(WorkflowStep,row.step_id)
        if row.payload.get('summary_id')!=step.active_artifact_id:continue
        from ainovel.agents.memory_evidence import MemoryEvidenceError
        try:body=MemoryFirstService(session).body(workflow_id,row.ordinal)
        except MemoryEvidenceError:continue
        if row.payload['body_hash']==body.content_hash:valid.append(row)
    return valid


def open_blockers(session,workflow_id,*,through=None):
    return any(i['status'] in ('OPEN','DEFERRED') and i.get('depends_on_next')
        for row in interventions(session,workflow_id) if through is None or row.ordinal<=through
        for i in row.payload['items'])


def decide(session,workflow_id,revision,artifact_id,index,action,note):
    from ainovel.services.partial_approval import PartialApprovalService
    if action not in ('DEFERRED','INTENTIONAL','RESOLVED') or not 1<=len(note.strip())<=300:
        raise ValueError('请填写简短的作者决定，最多300字')
    try:
        w=author_lock(session,workflow_id,revision)
        row=next((r for r in interventions(session,w.id) if r.id==artifact_id),None)
        if not row or not 0<=index<len(row.payload['items']):raise ValueError('问题版本已变化')
        data=deepcopy(row.payload);item=data['items'][index]
        if item['status'] not in ('OPEN','DEFERRED'):raise ValueError('该问题已处理')
        item.update(status=action,note=note.strip());data['revision']+=1;row.payload=data
        row.content_hash=sha256(json.dumps(data,sort_keys=True).encode()).hexdigest()
        w.revision+=1
        session.add(AuditEvent(id=str(uuid4()),project_id=w.project_id,entity_type='workflow',entity_id=w.id,
            action='author_intervention_decided',actor='author',details={'artifact_id':row.id,'index':index,'decision':action}))
        session.flush()
        if w.last_error_code=='author_decision_required' and not open_blockers(session,w.id):
            w.last_error_code=None;w.last_error_detail=None
        session.commit()
    except Exception:session.rollback();raise


def author_lock(session,workflow_id,revision):
    from ainovel.services.partial_approval import PartialApprovalService, active_segment
    from ainovel.services.workflows import WorkflowService
    session.execute(update(GenerationWorkflow).where(GenerationWorkflow.id==workflow_id)
        .values(revision=GenerationWorkflow.revision));session.expire_all()
    w=session.get(GenerationWorkflow,workflow_id)
    if not w or w.status!='AWAITING_CONTENT_APPROVAL':
        return PartialApprovalService(session)._lock(workflow_id,revision,'author')
    p=session.get(NovelProject,w.project_id)
    batch=session.get(WritingBatch,w.candidate_batch_id)
    if (w.revision!=revision or not p or p.active_workflow_id!=w.id or not batch
            or batch.source_workflow_id!=w.id or p.active_batch_id!=batch.id
            or batch.status!='ready_for_review' or active_segment(session,w.id)
            or not WorkflowService(session)._inputs_are_current(w,p)):
        raise ValueError('任务版本或审阅范围已变化，请刷新后操作')
    PartialApprovalService(session)._assert_idle(w)
    return w


def undo_adjustment(session,workflow_id,revision,artifact_id):
    """Restore only the exact auto-edit, retaining subsequent body checkpoints."""
    from ainovel.services.partial_approval import approved_through
    from ainovel.services.character_memory import CharacterMemoryService
    from ainovel.models import ContextSource
    from ainovel.services.batches import BatchService
    try:
        w=author_lock(session,workflow_id,revision)
        row=session.get(WorkflowArtifact,artifact_id)
        if (not row or row.workflow_id!=w.id or row.kind!='creation_adjustments'
                or row.payload.get('status')!='APPLIED' or row.ordinal<=approved_through(session,w.id)):
            raise ValueError('该修改已撤销或正文已获批准，请通过正式修订处理')
        body=MemoryFirstService(session).body(w.id,row.ordinal)
        if body.content_hash!=row.payload['after_hash']:raise ValueError('正文已变更，不能覆盖后续编辑')
        rejected_batch_id=w.candidate_batch_id
        if w.candidate_batch_id:
            BatchService(session)._reject_in_transaction(w.candidate_batch_id,'作者撤销自动修改，保留正文重新检查')
            w.candidate_batch_id=None
        steps=list(session.scalars(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,
            WorkflowStep.kind.in_(('WRITING','VALIDATING_CHAPTER','SUMMARIZING','REVIEWING','CREATING_CANDIDATE_BATCH')))
            .order_by(WorkflowStep.position)))
        target=next(s for s in steps if s.kind=='WRITING' and s.ordinal==row.ordinal)
        affected=[s for s in steps if s.position>=target.position]
        invalid=[s.active_artifact_id for s in affected if s.active_artifact_id]
        CharacterMemoryService(session).invalidate(invalid,'author')
        session.execute(update(ContextSource).where(ContextSource.state_scope==f'workflow:{w.id}',
            ContextSource.source_id.in_(invalid)).values(state_scope=f'archived:{row.id}'))
        for step in affected:
            if step.kind=='WRITING' and step.active_artifact_id:
                state=session.scalar(select(ChapterDraftRepair).where(ChapterDraftRepair.writing_step_id==step.id))
                if step.id==target.id:
                    payload=deepcopy(row.payload['before_payload']);state.latest_payload=payload
                    from ainovel.services.counting import count_visible_characters
                    state.visible_count=count_visible_characters(payload['body']);state.draft_revision+=1
                    restored=WorkflowArtifact(id=str(uuid4()),workflow_id=w.id,step_id=step.id,kind='chapter_work_draft',
                        ordinal=step.ordinal,text_content=payload['body'],payload=payload,
                        content_hash=sha256(payload['body'].encode()).hexdigest(),visible_char_count=state.visible_count)
                    session.add(restored);session.flush();step.active_artifact_id=restored.id
                session.add(WorkflowArtifact(id=str(uuid4()),workflow_id=w.id,step_id=step.id,kind='creation_reuse',
                    ordinal=step.ordinal,payload={'artifact_id':step.active_artifact_id,'step_revision':step.revision+1},
                    content_hash=row.content_hash))
            step.active_artifact_id=None;step.status='PENDING';step.revision+=1
        target.status='PAUSED';w.current_position=target.position;w.status='PAUSED_AUTHOR_CONFIRMATION';w.revision+=1
        w.last_error_code=None;w.last_error_detail=None
        row.payload={**row.payload,'status':'UNDONE'}
        # Keep a scoped author instruction so the same text is not changed again.
        session.add(AuditEvent(id=str(uuid4()),project_id=w.project_id,entity_type='workflow',entity_id=w.id,
            action='creation_adjustment_undone',actor='author',details={'artifact_id':row.id,'ordinal':row.ordinal,
                'rejected_batch_id':rejected_batch_id}))
        session.commit()
    except Exception:session.rollback();raise


def reuse_body(session,claim,worker,now):
    row=session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.step_id==claim.id,WorkflowArtifact.kind=='creation_reuse')
        .order_by(WorkflowArtifact.created_at.desc(),WorkflowArtifact.id.desc()).limit(1))
    if not row or row.payload.get('used'):return False
    from ainovel.services.workflows import WorkflowService
    session.execute(update(GenerationWorkflow).where(GenerationWorkflow.id==claim.workflow_id)
        .values(revision=GenerationWorkflow.revision));session.expire_all()
    step=session.get(WorkflowStep,claim.id);w=session.get(GenerationWorkflow,claim.workflow_id)
    body=session.get(WorkflowArtifact,row.payload['artifact_id']);p=session.get(NovelProject,w.project_id)
    if (not body or body.step_id!=step.id or sha256(body.text_content.encode()).hexdigest()!=body.content_hash
            or w.current_position!=step.position or step.status!='RUNNING' or step.revision!=claim.revision
            or step.lease_owner!=worker or not step.lease_expires_at or step.lease_expires_at<=now
            or not p or p.active_workflow_id!=w.id or not WorkflowService(session)._inputs_are_current(w,p)):
        raise ValueError('保存的正文版本已变化')
    step.active_artifact_id=body.id;step.status='COMPLETED';step.revision+=1;step.lease_owner=step.lease_expires_at=None
    w.current_position=step.position+1;w.revision+=1
    row.payload={**row.payload,'used':True}
    session.commit();return True


def upgrade_recurring(session,w,ordinal,candidates):
    """Look up matching subjects only, in current valid drafts or approved text."""
    mention=func.json_each(WorkflowArtifact.payload['memory_candidates']).table_valued('value').alias('mention')
    subject=func.json_extract(mention.c.value,'$.subject')
    quote=func.json_extract(mention.c.value,'$.quote')
    accepted=select(Chapter.id).join(WritingBatch,Chapter.batch_id==WritingBatch.id).where(
        Chapter.project_id==w.project_id,Chapter.status.in_(('official','published')),WritingBatch.status=='approved',
        WritingBatch.source_workflow_id==WorkflowArtifact.workflow_id,Chapter.body==WorkflowArtifact.text_content).exists()
    for c in candidates:
        if c.tier!='C' or c.category not in {'CHARACTERS','LOCATIONS','ITEMS'}:continue
        if c.importance=='high' and c.future_relevance:
            c.tier='B';continue
        prior=session.scalar(select(WorkflowArtifact.id).join(WorkflowStep,WorkflowStep.active_artifact_id==WorkflowArtifact.id)
            .join(mention,true()).where(WorkflowArtifact.kind=='chapter_draft',WorkflowStep.status=='COMPLETED',
                or_((WorkflowArtifact.workflow_id==w.id)&(WorkflowArtifact.ordinal<ordinal),accepted),
                subject==c.subject,func.json_extract(mention.c.value,'$.category')==c.category,
                func.instr(WorkflowArtifact.text_content,quote)>0,func.instr(quote,c.subject)>0,
                func.json_extract(mention.c.value,'$.confidence')>=.7).limit(1))
        if prior:c.tier='B'
    return candidates
