"""Author feedback → one proposal → explicit adoption → scoped recheck."""
from copy import deepcopy
from dataclasses import asdict
from hashlib import sha256
import json
from uuid import uuid4
from sqlalchemy import select, update, func
from ainovel.models import (GenerationWorkflow, WorkflowStep, WorkflowArtifact, NovelProject,
                            ReviewNote, ContextSource)
from ainovel.services.partial_approval import (PartialApprovalService, active_segment,
    approved_through, fingerprint, transactional)
from ainovel.agents.author_edit import AuthorEditProposal, RangeEditProposal, TextEdit, apply_edits, EDIT_PROMPT


def edit_request(session, step_id):
    return session.scalar(select(WorkflowArtifact).where(
        WorkflowArtifact.step_id == step_id, WorkflowArtifact.kind == 'author_edit_request'))


def _edits_with_status(workflow_id, status):
    return select(WorkflowArtifact).where(
        WorkflowArtifact.workflow_id == workflow_id,
        WorkflowArtifact.kind == 'author_edit_request',
        WorkflowArtifact.payload['status'].as_string() == status,
    ).order_by(WorkflowArtifact.created_at.desc(), WorkflowArtifact.id.desc())


def open_edit(session, workflow_id):
    return session.scalar(_edits_with_status(workflow_id, 'OPEN').limit(1))


def unfinished_recheck(session, workflow_id):
    return session.scalar(_edits_with_status(workflow_id, 'APPLIED').limit(1))


def editable_body(session, workflow_id, ordinal):
    partial=PartialApprovalService(session)
    return (partial._artifact(workflow_id,'chapter_draft',ordinal)
            or partial._artifact(workflow_id,'chapter_work_draft',ordinal))


def selected_bodies(session, workflow, start, end):
    if not approved_through(session,workflow.id) < start <= end <= workflow.requested_chapters:
        raise ValueError('请选择本批未批准章节，结束章须大于或等于起始章')
    bodies = {}
    for number in range(start, end + 1):
        body = editable_body(session, workflow.id, number)
        if body is None:
            raise ValueError(f'本批第 {number} 章尚无可修改正文，请调整范围')
        bodies[number] = body
    return bodies


def proposal_schema(session, step_id):
    request = edit_request(session, step_id)
    return RangeEditProposal if request and request.payload.get('sources') else AuthorEditProposal


class AuthorEditService:
    def __init__(self, session):
        self.session = session
        self.partial = PartialApprovalService(session)

    def _lock(self, workflow_id, revision):
        from ainovel.services.workflows import WorkflowService
        self.session.execute(update(GenerationWorkflow).where(GenerationWorkflow.id == workflow_id)
                             .values(revision=GenerationWorkflow.revision))
        self.session.expire_all()
        w = self.partial._workflow(workflow_id)
        project = self.session.get(NovelProject, w.project_id)
        if (w.revision != revision or project.active_workflow_id != w.id or
                not WorkflowService(self.session)._inputs_are_current(w, project)):
            raise ValueError('页面或设定已变化，请刷新后重新提交')
        self.partial._assert_idle(w)
        return w

    def _sources(self, request):
        w = self.partial._workflow(request.workflow_id)
        from ainovel.services.workflows import WorkflowService
        project = self.session.get(NovelProject, w.project_id)
        if project.active_workflow_id != w.id or not WorkflowService(self.session)._inputs_are_current(w, project):
            raise ValueError('当前项目或设定已变化，不能应用旧提案')
        data = request.payload
        bodies = selected_bodies(self.session, w, data['ordinal'], data.get('end_ordinal', data['ordinal']))
        sources = data.get('sources') or [data]
        plan = self.partial._plan(w.id)
        if (data['status'] != 'OPEN' or plan.id != data['plan_id']
                or fingerprint(plan.payload) != data['plan_hash']):
            raise ValueError('计划或审批状态已变化，请重新提出意见')
        for source in sources:
            body = bodies[source['ordinal']]
            if (body.id != source['body_id'] or body.content_hash != source['body_hash']
                    or sha256(body.payload['body'].encode()).hexdigest() != source['body_hash']):
                raise ValueError('所选正文已变化，请重新提出意见')
        return w, bodies

    @transactional
    def prepare(self, workflow_id, revision, ordinal, feedback, end_ordinal=None):
        w = self._lock(workflow_id, revision)
        pending_review = w.status == 'REVIEWING_BATCH' and self.session.scalar(
            select(WorkflowStep.id).where(WorkflowStep.workflow_id == w.id,
                WorkflowStep.position == w.current_position, WorkflowStep.kind == 'REVIEWING',
                WorkflowStep.status == 'PENDING'))
        if not pending_review and w.status not in {'PAUSED_ATTEMPTS','PAUSED_PROVIDER','PAUSED_REVIEW','PAUSED_AUTHOR_CONFIRMATION',
                            'PAUSED_CONTEXT_OVERFLOW','AWAITING_CONTENT_APPROVAL'}:
            raise ValueError('请等待当前写作停止后再提交修改')
        if open_edit(self.session, w.id):
            raise ValueError('已有局部修改待处理，请先查看、采用或放弃该提案')
        if unfinished_recheck(self.session,w.id):
            raise ValueError('已有修改待重新检查，请先完成复检，再提交新的修改意见')
        if not isinstance(feedback, str) or not 1 <= len(feedback.strip()) <= 6000:
            raise ValueError('请填写1–6000字修改意见')
        end = ordinal if end_ordinal is None else end_ordinal
        bodies = selected_bodies(self.session, w, ordinal, end)
        body = bodies[ordinal]
        plan = self.partial._plan(w.id)
        position = self.session.scalar(select(func.max(WorkflowStep.position)).where(WorkflowStep.workflow_id == w.id)) + 1
        step = WorkflowStep(id=str(uuid4()), workflow_id=w.id, kind='AUTHOR_EDIT', ordinal=-position,
                            position=position, status='PENDING', attempt_count=0, revision=1)
        self.session.add(step); self.session.flush()
        data = dict(status='OPEN', ordinal=ordinal, feedback=feedback.strip(), body_id=body.id,
                    body_hash=body.content_hash, plan_id=plan.id, plan_hash=fingerprint(plan.payload),
                    resume_position=w.current_position, resume_status=w.status)
        if end != ordinal:
            data.update(end_ordinal=end, sources=[dict(ordinal=n,body_id=b.id,body_hash=b.content_hash)
                                                  for n,b in bodies.items()])
        request = WorkflowArtifact(id=str(uuid4()), workflow_id=w.id, step_id=step.id,
            kind='author_edit_request', ordinal=ordinal, payload=data, content_hash=fingerprint(data))
        self.session.add(request)
        from ainovel.services.memory_first import MemoryFirstService
        book_number = MemoryFirstService(self.session).chapter_number(w, ordinal)
        book_end = MemoryFirstService(self.session).chapter_number(w, end)
        existing_note = self.session.scalar(select(ReviewNote.id).where(ReviewNote.project_id==w.project_id,
            ReviewNote.deleted.is_(False), ReviewNote.body==feedback.strip(),
            ReviewNote.start_chapter==book_number, ReviewNote.end_chapter==book_end).limit(1))
        if existing_note is None:
            self.session.add(ReviewNote(id=str(uuid4()), project_id=w.project_id, source_key='author-edit:'+request.id,
                body=feedback.strip(), start_chapter=book_number, end_chapter=book_end))
        w.current_position=position; w.status='REVIEWING_BATCH'; w.revision+=1
        self.partial._audit(w, 'author_edit_requested', 'author', {'request_id':request.id,'ordinal':ordinal})
        return request

    def build_request(self, step, capabilities, timeout):
        from ainovel.providers.contracts import ModelRequest
        from ainovel.context import ConservativeEstimator, RequiredContextOverflow, effective_input_capacity
        request = edit_request(self.session, step.id)
        if not request or step.attempt_count:
            raise ValueError('本提案已尝试调用；不会自动重复发送，请返回审阅调整意见')
        w, bodies = self._sources(request)
        from ainovel.workflows.orchestrator import WorkflowOrchestrator
        schema = proposal_schema(self.session, step.id)
        prompt = EDIT_PROMPT
        if schema is RangeEditProposal:
            prompt = prompt.replace('{"old":','{"ordinal":2,"old":')
            prompt += ' 每项 ordinal 必须是该片段所属的实际批内章号。只返回需要修改的章节，逐章执行局部修改限制。'
            payload = {'feedback':request.payload['feedback'], 'chapters':[
                {'ordinal':n,'title':b.payload.get('title',''),'body':b.payload['body'],
                 'plan':WorkflowOrchestrator._chapter_plan(self.session,w,n)} for n,b in bodies.items()]}
        else:
            number, body = next(iter(bodies.items()))
            payload = {'chapter':body.payload,'feedback':request.payload['feedback'],
                       'plan':WorkflowOrchestrator._chapter_plan(self.session,w,number)}
        output = min(w.writer_output_tokens, 16000, capabilities.max_output_tokens)
        capacity = effective_input_capacity(w.writer_input_tokens, capabilities.context_window, output)
        result = ModelRequest(w.model_name, prompt, payload, schema.model_json_schema(),
            capacity, output, timeout, {'agent_role':'author_editor','schema_name':'author_edit_proposal',
            'workflow_id':w.id,'step_id':step.id,'ordinal':str(request.payload['ordinal']),
            'round':str(step.position),'attempt':'1','generation_version':str(w.generation_version)})
        estimated=ConservativeEstimator().estimate(json.dumps(asdict(result),ensure_ascii=False))
        if estimated>capacity: raise RequiredContextOverflow('author_edit_input',estimated,capacity)
        return result

    def validate(self, step_id, payload):
        request = edit_request(self.session, step_id)
        if not request: raise ValueError('修改来源不存在')
        _, bodies = self._sources(request)
        if not request.payload.get('sources'):
            n = request.payload['ordinal']
            return {n: apply_edits(bodies[n].payload['body'], AuthorEditProposal.model_validate(payload))}
        grouped = {}
        for change in RangeEditProposal.model_validate(payload).edits:
            if change.ordinal not in bodies:
                raise ValueError('提案引用了所选范围之外的章节')
            grouped.setdefault(change.ordinal, []).append(TextEdit(old=change.old,new=change.new))
        return {n: apply_edits(bodies[n].payload['body'], AuthorEditProposal(edits=items))
                for n,items in grouped.items()}

    @transactional
    def start_recheck(self, request_id, revision):
        request=self.session.get(WorkflowArtifact,request_id)
        if not request or request.kind!='author_edit_request' or request.payload['status']!='APPLIED':
            raise ValueError('没有待复检的已采用修改')
        w=self._lock(request.workflow_id,revision)
        if w.status not in {'PAUSED_AUTHOR_CONFIRMATION','PAUSED_ATTEMPTS','PAUSED_PROVIDER','PAUSED_REVIEW','PAUSED_CONTEXT_OVERFLOW'}:
            raise ValueError('请等待当前检查停止')
        checks=[self.session.get(WorkflowStep,i) for i in request.payload['recheck_steps']]
        current=next((s for s in checks if s.position==w.current_position),None)
        if current is None or current.status=='COMPLETED': raise ValueError('检查位置已变化，请返回审阅')
        from ainovel.services.llm_diagnostics import enforce_cooldown
        from ainovel.services.workflows import WorkflowService
        service=WorkflowService(self.session)
        enforce_cooldown(self.session,w.id,service.clock.now())
        plan=self.partial._plan(w.id)
        # Explicit author grant for each remaining check, without resetting usage/history.
        for step in checks:
            if step.position<current.position or step.status=='COMPLETED': continue
            self.partial._audit(w,'chapter_retry_authorized','author',{'step_id':step.id,'ordinal':step.ordinal,
                'attempt_number':step.attempt_count+1,'plan_id':plan.id,'plan_hash':plan.content_hash,
                'continue_generation':True,'author_edit_request_id':request.id})
        current.status='PENDING';current.revision+=1
        w.status='GENERATING_CHAPTERS';w.revision+=1
        w.last_error_code=w.last_error_detail=None
        return w

    @transactional
    def discard(self, request_id, revision):
        request = self.session.get(WorkflowArtifact, request_id)
        if not request or request.kind != 'author_edit_request': raise ValueError('修改请求不存在')
        w = self._lock(request.workflow_id, revision)
        if request.payload['status'] != 'OPEN': raise ValueError('提案已处理，请刷新页面')
        step = self.session.get(WorkflowStep,request.step_id)
        step.status='COMPLETED'; step.revision+=1
        if w.current_position==step.position:
            w.current_position=request.payload['resume_position'];w.status=request.payload['resume_status']
        w.revision+=1
        request.payload={**request.payload,'status':'DISCARDED'}
        request.content_hash=fingerprint(request.payload)
        return w

    @transactional
    def adopt(self, request_id, revision):
        request = self.session.get(WorkflowArtifact, request_id)
        if not request or request.kind != 'author_edit_request': raise ValueError('修改请求不存在')
        w = self._lock(request.workflow_id, revision)
        _, bodies = self._sources(request)
        proposal_step = self.session.get(WorkflowStep, request.step_id)
        if w.current_position!=proposal_step.position:
            raise ValueError('当前任务已进入其他步骤，请放弃旧提案并返回审阅')
        proposal = self.session.get(WorkflowArtifact, proposal_step.active_artifact_id) if proposal_step.active_artifact_id else None
        if proposal_step.status != 'COMPLETED' or not proposal or proposal.kind != 'author_edit_proposal':
            raise ValueError('尚无可采用的完整提案，请查看失败原因或返回审阅')
        changed = self.validate(proposal_step.id, proposal.payload)
        segment = active_segment(self.session, w.id)
        if segment:
            self.partial._close_segment(segment,w,'CANCELLED','作者采用局部正文修改，需重新检查','author')
        elif w.candidate_batch_id:
            from ainovel.services.batches import BatchService
            BatchService(self.session)._reject_in_transaction(w.candidate_batch_id,'作者采用局部正文修改，需重新检查')
            w.candidate_batch_id=None
        new_ids = {}
        for number, text in changed.items():
            new_ids[number] = self._store_body(w,number,bodies[number],text)
        ordinal = min(changed)
        # Recheck affected continuity without resending completed chapters to the writer.
        completed_ordinals=list(self.session.scalars(select(WorkflowStep.ordinal).where(
            WorkflowStep.workflow_id==w.id,WorkflowStep.kind=='WRITING',WorkflowStep.status=='COMPLETED',WorkflowStep.ordinal>=ordinal)))
        checks=list(self.session.scalars(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,
            WorkflowStep.kind.in_(('VALIDATING_CHAPTER','SUMMARIZING')),WorkflowStep.ordinal.in_(completed_ordinals)).order_by(WorkflowStep.position)))
        invalid=[bodies[n].id for n in changed]+[s.active_artifact_id for s in checks if s.active_artifact_id]
        from ainovel.services.character_memory import CharacterMemoryService
        CharacterMemoryService(self.session).invalidate(invalid,'author')
        self.session.execute(update(ContextSource).where(ContextSource.state_scope==f'workflow:{w.id}',
            ContextSource.source_id.in_(invalid)).values(state_scope=f'archived:{request.id}'))
        for check in checks:
            check.active_artifact_id=None;check.status='PENDING';check.revision+=1
        for check in self.session.scalars(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,
                WorkflowStep.kind.in_(('REVIEWING','CREATING_CANDIDATE_BATCH')),WorkflowStep.ordinal.is_(None))):
            check.active_artifact_id=None;check.status='PENDING';check.revision+=1
        if not checks: raise ValueError('缺少章节复检步骤，未应用修改')
        checks[0].status='PAUSED'
        w.current_position=checks[0].position;w.status='PAUSED_AUTHOR_CONFIRMATION';w.revision+=1
        request.payload={**request.payload,'status':'APPLIED','new_body_id':new_ids[ordinal],'new_body_ids':list(new_ids.values()),
                         'recheck_steps':[s.id for s in checks]}
        request.content_hash=fingerprint(request.payload)
        self.partial._audit(w,'author_edit_applied','author',{'request_id':request.id,'body_ids':list(new_ids.values())})
        return w

    def _store_body(self,w,ordinal,body,changed):
        writer = self.session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,
            WorkflowStep.kind=='WRITING',WorkflowStep.ordinal==ordinal))
        from ainovel.models import ChapterDraftRepair
        repair = self.session.scalar(select(ChapterDraftRepair).where(ChapterDraftRepair.writing_step_id==writer.id))
        payload = {**deepcopy(repair.latest_payload if repair else body.payload),'body':changed}
        # Old evidence/character mentions refer to the previous text, never reuse them.
        if 'character_mentions' in payload: payload['character_mentions']=[]
        # Re-extract facts after prose edits instead of accepting old candidate facts.
        payload.pop('memory_candidates',None)
        from ainovel.services.counting import count_visible_characters
        new = WorkflowArtifact(id=str(uuid4()),workflow_id=w.id,step_id=writer.id,
            kind='chapter_work_draft' if w.generation_version==2 else 'chapter_draft',
            ordinal=ordinal,payload=payload,text_content=changed,visible_char_count=count_visible_characters(changed),
            content_hash=sha256(changed.encode()).hexdigest())
        self.session.add(new); self.session.flush()
        writer.active_artifact_id=new.id;writer.revision+=1
        if repair:
            repair.latest_payload=deepcopy(payload);repair.visible_count=new.visible_char_count
            repair.draft_revision+=1;repair.repair_pending=False
        return new.id


def recheck_transition(session, workflow, step):
    if step.kind not in {'SUMMARIZING'}: return None
    rows=session.scalars(_edits_with_status(workflow.id, 'APPLIED'))
    for row in rows:
        ids=row.payload.get('recheck_steps',[])
        if step.id not in ids: continue
        remaining=ids[ids.index(step.id)+1:]
        if remaining:
            following=session.get(WorkflowStep,remaining[0])
            return 'GENERATING_CHAPTERS',following.position,'COMPLETED',True
        row.payload={**row.payload,'status':'RECHECKED'};row.content_hash=fingerprint(row.payload)
        following=session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id==workflow.id,
            WorkflowStep.ordinal>0,WorkflowStep.position>step.position,WorkflowStep.status!='COMPLETED')
            .order_by(WorkflowStep.position))
        return 'PAUSED_AUTHOR_CONFIRMATION',following.position if following else step.position,'COMPLETED',True
    return None
