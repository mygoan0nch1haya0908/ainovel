"""Bounded, provenance-checked summary revisions. Never changes chapter prose."""
from copy import deepcopy
from hashlib import sha256
from uuid import uuid4
from sqlalchemy import select, update, func, inspect
from ainovel.models import CorrectionCycle, WorkflowStep, WorkflowArtifact, ContextSource
from ainovel.services.partial_approval import PartialApprovalService, active_segment, approved_through, fingerprint, transactional
from ainovel.services.correction_validation import replace_name_leaf, explicit_role_binding, conflicting_role_binding, name_edit


def pointer_value(value,path):
    if not path.startswith('/'):
        raise ValueError('invalid source path')
    for part in path.split('/')[1:]:
        part=part.replace('~1','/').replace('~0','~')
        if isinstance(value,list):
            if not part.isdecimal() or str(int(part))!=part:
                raise ValueError('invalid source index')
            value=value[int(part)]
        else:
            value=value[part]
    return value


def source_text(value):
    if isinstance(value,str):return value
    values=value.values() if isinstance(value,dict) else value if isinstance(value,list) else []
    return '\n'.join(source_text(item) for item in values)


class AutomaticCorrectionService:
    def __init__(self,session):
        self.session=session
        self.partial=PartialApprovalService(session)

    def maybe_start_automatic(self,workflow_id):
        """Called after a completed review, never by a page GET or polling loop."""
        from ainovel.services.writing_maintenance import maintenance_enabled
        if not maintenance_enabled(self.session,workflow_id):
            return False
        w=self.partial._workflow(workflow_id)
        if w.status!='PAUSED_REVIEW':
            return False
        step=self.session.scalar(select(WorkflowStep).where(
            WorkflowStep.workflow_id==w.id,WorkflowStep.position==w.current_position,
            WorkflowStep.kind=='REVIEWING'))
        if not step or self.session.scalar(select(CorrectionCycle.id).where(
                CorrectionCycle.workflow_id==w.id,CorrectionCycle.review_step_id==step.id)):
            return False
        artifact=self.session.get(WorkflowArtifact,step.active_artifact_id) if step.active_artifact_id else None
        if not artifact or artifact.payload.get('passed') is not False or artifact.payload.get('evidence_queries'):
            return False
        cycle=self.authorize(w.id,w.revision,'system')
        # authorize() repeats ownership/idle checks and freezes this cycle's policy.
        if cycle.proposal_reserved or not cycle.bindings.get('automatic_maintenance_v1'):
            return False
        from ainovel.services.character_matching import local_name_proposal
        proposal=local_name_proposal(self.session,cycle.id)
        if proposal is not None:
            cycle.proposal=proposal.model_dump(mode='json')
            cycle.status='APPLY';cycle.revision+=1
            cycle.bindings={**cycle.bindings,'proposal_source':'local_character_match'}
            self.partial._audit(w,'correction_local_proposal','system',{'cycle_id':cycle.id})
            self.session.commit()
            self._apply_automatic(cycle)
            return True
        self.start(cycle.id,cycle.revision,'system')
        if cycle.status=='APPLY' and not cycle.bindings.get('requires_identity_confirmation'):
            self._apply_automatic(cycle)
        return True

    @transactional
    def retry(self,cycle_id,expected_revision,actor):
        """One explicitly authorized proposal; retain the previous cycle and usage."""
        old=self.session.get(CorrectionCycle,cycle_id)
        if not old:raise ValueError('cycle missing')
        w=self.partial._lock(old.workflow_id,expected_revision,actor,allow_segment=True)
        if old.status!='AUTHOR' or old.applied or old.recheck_reserved:
            raise ValueError('only unapplied failed proposals can be retried')
        current=self.session.scalar(select(WorkflowStep).where(
            WorkflowStep.workflow_id==w.id,WorkflowStep.position==w.current_position))
        if not current or current.id!=old.bindings.get('proposal_step_id'):
            raise ValueError('not the current correction')
        self._current(old)
        from ainovel.services.llm_diagnostics import enforce_cooldown
        from ainovel.services.workflows import WorkflowService
        service=WorkflowService(self.session)
        enforce_cooldown(self.session,w.id,service.clock.now())
        input_budget,output_budget=service._step_token_budget(w,current)
        if w.generation_version==2 and (
            w.model_call_limit is None or w.total_input_token_limit is None or w.total_output_token_limit is None
            or w.model_calls_used>=w.model_call_limit
            or w.actual_input_tokens+input_budget>w.total_input_token_limit
            or w.actual_output_tokens+output_budget>w.total_output_token_limit):
            raise ValueError('remaining task budget is insufficient')
        revision=self.session.scalar(select(func.max(CorrectionCycle.review_revision)).where(
            CorrectionCycle.workflow_id==w.id,CorrectionCycle.review_step_id==old.review_step_id))+1
        bindings={k:v for k,v in old.bindings.items() if k!='proposal_step_id'}
        from ainovel.services.character_memory import character_snapshot
        snapshot=character_snapshot(self.session,w.id)
        if snapshot and snapshot.parameters.get('automatic_maintenance_v1') is True:
            bindings.update(automatic_maintenance_v1=True,
                maintenance_authorization_id=snapshot.parameters['maintenance_authorization_id'])
        new=CorrectionCycle(id=str(uuid4()),workflow_id=w.id,review_step_id=old.review_step_id,
            review_revision=revision,status='PROPOSE',bindings={**bindings,'supersedes_cycle_id':old.id})
        self.session.add(new);self.session.flush()
        self.partial._audit(w,'correction_retry_authorized',actor,{'previous_cycle_id':old.id,'cycle_id':new.id})
        self.start(new.id,new.revision,actor)
        if new.status=='APPLY' and new.bindings.get('automatic_maintenance_v1') and not new.bindings.get('requires_identity_confirmation'):
            self._apply_automatic(new)
        return new

    def confirm(self,cycle_id,expected_revision,actor,*,identity_confirmed=False):
        return self.apply_and_recheck(cycle_id,expected_revision,actor,identity_confirmed=identity_confirmed)

    def _apply_automatic(self,cycle):
        try:
            w=self.partial._workflow(cycle.workflow_id)
            self.apply_and_recheck(cycle.id,w.revision,'system')
        except ValueError as error:
            # Persist a recoverable author action without resending a saved proposal.
            self.session.rollback()
            self.session.refresh(cycle)
            cycle.reasons=[str(error)]
            cycle.revision+=1
            self.session.commit()

    def apply_and_recheck(self,cycle_id,expected_revision,actor,*,identity_confirmed=False):
        from ainovel.agents.correction_contracts import CorrectionProposal
        try:
            cycle=self.session.get(CorrectionCycle,cycle_id)
            if not cycle:raise ValueError('cycle missing')
            w=self.partial._lock(cycle.workflow_id,expected_revision,actor,allow_segment=True)
            if cycle.status!='APPLY' or cycle.applied or not cycle.proposal:
                raise ValueError('no pending proposal')
            if cycle.bindings.get('requires_identity_confirmation'):
                if actor!='author' or identity_confirmed is not True:
                    raise ValueError('author must confirm narrative identity evidence')
                cycle.bindings={**cycle.bindings,'identity_confirmation':fingerprint(cycle.proposal)}
                self.session.flush()
            from ainovel.services.workflows import WorkflowService
            from ainovel.services.llm_diagnostics import enforce_cooldown
            service=WorkflowService(self.session)
            enforce_cooldown(self.session,w.id,service.clock.now())
            review=self.session.get(WorkflowStep,cycle.review_step_id)
            input_budget,output_budget=service._step_token_budget(w,review)
            if w.generation_version==2 and (
                w.model_call_limit is None or w.total_input_token_limit is None or w.total_output_token_limit is None
                or w.model_calls_used>=w.model_call_limit
                or w.actual_input_tokens+input_budget>w.total_input_token_limit
                or w.actual_output_tokens+output_budget>w.total_output_token_limit):
                raise ValueError('remaining recheck budget is insufficient; proposal not applied')
            self.partial._audit(w,'correction_proposal_confirmed',actor,{'cycle_id':cycle.id})
            self.apply(cycle.id,CorrectionProposal.model_validate(cycle.proposal),cycle.revision)
            self.schedule_recheck(cycle.id)
        except Exception:
            self.session.rollback();raise

    def for_step(self,step_id):
        if not inspect(self.session.connection()).has_table('correction_cycles'):
            return None
        step=self.session.get(WorkflowStep,step_id)
        return next((c for c in self.session.scalars(select(CorrectionCycle).where(CorrectionCycle.workflow_id==step.workflow_id)
            .order_by(CorrectionCycle.review_revision.desc()))
            if c.bindings.get('proposal_step_id')==step_id or (c.review_step_id==step_id and c.recheck_reserved)),None)

    def recover(self,cycle_id,expected_revision,actor):
        """Replay saved local results only. A reserved unknown response is never resent."""
        from ainovel.models import ModelAttempt
        cycle=self.session.get(CorrectionCycle,cycle_id)
        if not cycle:raise ValueError('cycle missing')
        w=self.partial._workflow(cycle.workflow_id)
        self.partial._lock(w.id,expected_revision,actor,allow_segment=True)
        if cycle.status=='PROPOSE' and cycle.proposal_attempt_id:
            attempt=self.session.get(ModelAttempt,cycle.proposal_attempt_id)
            step=self.session.get(WorkflowStep,cycle.bindings['proposal_step_id'])
            if attempt.status=='COMPLETED' and step.active_artifact_id:
                self.session.commit()
                self.after_completion(step.id,attempt.id)
                return
        elif cycle.status=='RECHECK' and cycle.applied and not cycle.recheck_reserved:
            self.session.commit();self.schedule_recheck(cycle.id);return
        self.session.rollback()
        raise ValueError('no saved local result can be recovered; no model request resent')

    @transactional
    def reserve_attempt(self,step_id,attempt_id):
        cycle=self.for_step(step_id)
        if not cycle:return
        self.session.execute(update(CorrectionCycle).where(CorrectionCycle.id==cycle.id).values(revision=CorrectionCycle.revision))
        self.session.refresh(cycle)
        field='proposal_attempt_id' if cycle.bindings.get('proposal_step_id')==step_id else 'recheck_attempt_id'
        if getattr(cycle,field) is not None or cycle.status not in ('PROPOSE','RECHECK'):
            from ainovel.providers.contracts import ProviderProtocolError
            raise ProviderProtocolError('automatic correction attempt already reserved')
        setattr(cycle,field,attempt_id);cycle.revision+=1

    @transactional
    def fail(self,step_id):
        cycle=self.for_step(step_id)
        if cycle and cycle.status in ('PROPOSE','RECHECK'):
            cycle.status='AUTHOR';cycle.reasons=['自动修正调用未完成；不会自动重试，请核对用量后由作者处理。'];cycle.revision+=1

    @transactional
    def start(self,cycle_id,expected_revision,actor):
        from ainovel.models import WorkflowPromptSnapshot
        from ainovel.agents.correction_policy import CORRECTION_OUTPUT_TOKENS
        from ainovel.agents.correction_contracts import CorrectionProposal
        cycle=self.session.get(CorrectionCycle,cycle_id)
        if not cycle or cycle.revision!=expected_revision or cycle.proposal_reserved or cycle.status!='PROPOSE':
            raise ValueError('correction already reserved')
        w,_,segment=self._current(cycle)
        from ainovel.services.correction_context import local_evidence_proposal, build_correction_context
        source_input=self._source_input(cycle)
        context=build_correction_context(source_input)
        if context['unresolved_reasons'] or any(
                {e['source_type'] for e in context['evidence'] if e['target_id']==t['target_id']}
                != {'chapter_draft','approved_plan'} for t in context['targets']):
            cycle.status='AUTHOR';cycle.revision+=1
            cycle.reasons=context['unresolved_reasons'] or ['缺少当前字段对应的正文或计划依据，请核对审阅意见。']
            cycle.bindings={**cycle.bindings,'local_context_blocked':True}
            w.status='PAUSED_AUTHOR_CONFIRMATION';w.revision+=1
            self.partial._audit(w,'correction_context_blocked',actor,{'cycle_id':cycle.id})
            return w
        proposal=local_evidence_proposal(source_input)
        if proposal is not None:
            reasons=self.validate(cycle.id,proposal)
            if not reasons or not self.validate(cycle.id,proposal,allow_narrative=True):
                cycle.proposal=proposal.model_dump(mode='json')
                cycle.status='APPLY';cycle.revision+=1
                cycle.bindings={**cycle.bindings,'proposal_source':'local_evidence',
                    'requires_identity_confirmation':bool(reasons)}
                w.status='PAUSED_AUTHOR_CONFIRMATION'
                w.current_position=self.session.get(WorkflowStep,cycle.review_step_id).position
                w.revision+=1
                self.partial._audit(w,'correction_local_proposal',actor,{'cycle_id':cycle.id,'identity_confirmation_required':bool(reasons)})
                return w
        original=self.session.scalar(select(WorkflowPromptSnapshot).where(
            WorkflowPromptSnapshot.workflow_id==w.id,WorkflowPromptSnapshot.role=='batch_reviewer'))
        snapshot=self.session.scalar(select(WorkflowPromptSnapshot).where(
            WorkflowPromptSnapshot.workflow_id==w.id,WorkflowPromptSnapshot.role=='summary_corrector'))
        if not snapshot:
            self.session.add(WorkflowPromptSnapshot(id=str(uuid4()),workflow_id=w.id,role='summary_corrector',
                prompt_version_id=original.prompt_version_id,parameters={**deepcopy(original.parameters),'max_output_tokens':CORRECTION_OUTPUT_TOKENS},
                output_schema=CorrectionProposal.model_json_schema(),prompt_body=
                '只提出摘要状态字段中可由正文及已批准计划同时证明的姓名修正。禁止改正文。'
                '每条绑定摘要完整payload指纹和精确来源引用（Python Unicode位置）。'
                '仅支持明确角色标签“角色：姓名”的一致证据；目标叶字段必须等于role。'
                '别名、冲突、推测及没有证据的错误写入unresolved_reasons，不得猜测。'))
        position=self.session.scalar(select(func.max(WorkflowStep.position)).where(WorkflowStep.workflow_id==w.id))+1
        step=WorkflowStep(id=str(uuid4()),workflow_id=w.id,kind='CORRECTING',ordinal=-position,position=position,
            status='PENDING',revision=1,attempt_count=0,protocol_failure_count=0)
        self.session.add(step)
        if segment:
            segment.artifact_manifest={**segment.artifact_manifest,'correction_step_id':step.id}
            segment.revision+=1
        cycle.bindings={**cycle.bindings,'proposal_step_id':step.id}
        cycle.proposal_reserved=True;cycle.revision+=1
        w.current_position=position;w.status='REVIEWING_BATCH';w.revision+=1
        self.partial._audit(w,'automatic_correction_started',actor,{'cycle_id':cycle.id})
        return w

    def proposal_input(self,step_id):
        step=self.session.get(WorkflowStep,step_id)
        cycles=self.session.scalars(select(CorrectionCycle).where(CorrectionCycle.workflow_id==step.workflow_id)).all()
        cycle=next((c for c in cycles if c.bindings.get('proposal_step_id')==step_id),None)
        if not cycle or cycle.status!='PROPOSE' or cycle.proposal_attempt_id:
            from ainovel.providers.contracts import ProviderProtocolError
            raise ProviderProtocolError('automatic correction request already dispatched')
        from ainovel.services.correction_context import build_correction_context
        return build_correction_context(self._source_input(cycle))

    def _source_input(self,cycle):
        """Local-only source material; never send this full payload to a model."""
        sources=[]
        for item in cycle.bindings['manifest']['chapters']:
            body=self.session.get(WorkflowArtifact,item['body_id']);summary=self.session.get(WorkflowArtifact,item['summary_id'])
            sources.append({'ordinal':item['ordinal'],'body':{'id':body.id,'version':body.content_hash,'payload':body.payload},
                'summary':{'id':summary.id,'payload_hash':item['summary_hash'],'payload':summary.payload}})
        plan=self.session.get(WorkflowArtifact,cycle.bindings['plan_id'])
        review=self.session.get(WorkflowArtifact,cycle.bindings['review_id'])
        from ainovel.services.character_matching import matching_context
        cards={}
        for item in cycle.bindings['manifest']['chapters']:
            for card in matching_context(self.session,cycle.workflow_id,item['ordinal']):
                if len(cards)<30:
                    cards[card['record_id']]=card
        return {'chapters':sources,'approved_plan':{'id':plan.id,'version':plan.content_hash,'payload':plan.payload},
            'issues':review.payload['issues'],'matching_characters':list(cards.values())}

    def after_completion(self,step_id,attempt_id):
        from ainovel.agents.correction_contracts import CorrectionProposal
        step=self.session.get(WorkflowStep,step_id)
        cycle=self.for_step(step_id)
        if not cycle:return
        if step.kind=='REVIEWING':
            artifact=self.session.get(WorkflowArtifact,step.active_artifact_id)
            cycle.status='DONE' if artifact and artifact.payload.get('passed') is True else 'AUTHOR'
            cycle.recheck_attempt_id=attempt_id;cycle.revision+=1;self.session.commit();return
        artifact=self.session.get(WorkflowArtifact,step.active_artifact_id)
        cycle.proposal_attempt_id=attempt_id;self.session.commit()
        if not artifact:return
        proposal=CorrectionProposal.model_validate(artifact.payload)
        reasons=self.validate(cycle.id,proposal)
        if reasons and not self.validate(cycle.id,proposal,allow_narrative=True):
            cycle.proposal=proposal.model_dump(mode='json')
            cycle.status='APPLY';cycle.reasons=[];cycle.revision+=1
            cycle.bindings={**cycle.bindings,'requires_identity_confirmation':True}
            w=self.partial._workflow(cycle.workflow_id)
            w.status='PAUSED_AUTHOR_CONFIRMATION';w.revision+=1
            self.session.commit();return
        if reasons:
            cycle.status='AUTHOR';cycle.reasons=reasons;cycle.proposal=proposal.model_dump();cycle.revision+=1
            self.session.commit();return
        cycle.proposal=proposal.model_dump(mode='json')
        cycle.status='APPLY';cycle.reasons=[];cycle.revision+=1
        self.session.commit()
        if cycle.bindings.get('automatic_maintenance_v1') is True:
            self._apply_automatic(cycle)

    @transactional
    def schedule_recheck(self,cycle_id):
        cycle=self.session.get(CorrectionCycle,cycle_id)
        w=self.partial._workflow(cycle.workflow_id)
        self.partial._lock(w.id,w.revision,'system',allow_segment=True)
        self.session.refresh(cycle)
        if not cycle.applied or cycle.recheck_reserved or cycle.status!='RECHECK':
            raise ValueError('recheck already reserved')
        step=self.session.get(WorkflowStep,cycle.review_step_id)
        plan=self.partial._plan(w.id)
        self.partial._audit(w,'correction_recheck_authorized','author',{
            'cycle_id':cycle.id,'step_id':step.id,'attempt_number':step.attempt_count+1,
            'plan_id':plan.id,'plan_hash':plan.content_hash})
        cycle.recheck_reserved=True;cycle.revision+=1
        step.status='PENDING';step.revision+=1
        w.status='REVIEWING_BATCH';w.current_position=step.position;w.revision+=1

    @transactional
    def authorize(self,workflow_id,expected_revision,actor):
        w=self.partial._lock(workflow_id,expected_revision,actor,allow_segment=True)
        if w.status!='PAUSED_REVIEW':
            raise ValueError('failed content review required')
        step=self.session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,
            WorkflowStep.position==w.current_position,WorkflowStep.kind=='REVIEWING'))
        review=self.session.get(WorkflowArtifact,step.active_artifact_id) if step and step.active_artifact_id else None
        if not review or review.payload.get('passed') is not False or review.payload.get('evidence_queries'):
            raise ValueError('final failed review without pending evidence required')
        # A retry changes step revision, but must not grant a second automatic cycle.
        existing=self.session.scalar(select(CorrectionCycle).where(CorrectionCycle.workflow_id==w.id,
            CorrectionCycle.review_step_id==step.id))
        if existing:
            return existing
        segment=active_segment(self.session,w.id)
        if segment:
            self.partial._verify(segment)
        start=segment.start_ordinal if segment else approved_through(self.session,w.id)+1
        end=segment.end_ordinal if segment else w.requested_chapters
        plan=self.partial._plan(w.id)
        bindings={'manifest':self.partial._manifest(w,start,end),'start':start,'end':end,
            'plan_id':plan.id,'plan_hash':fingerprint(plan.payload),'review_id':review.id,
            'review_hash':fingerprint(review.payload),'segment_id':segment.id if segment else None}
        from ainovel.services.character_memory import character_snapshot
        snapshot=character_snapshot(self.session,w.id)
        if snapshot and snapshot.parameters.get('automatic_maintenance_v1') is True:
            bindings.update(automatic_maintenance_v1=True,
                maintenance_authorization_id=snapshot.parameters['maintenance_authorization_id'])
        cycle=CorrectionCycle(id=str(uuid4()),workflow_id=w.id,review_step_id=step.id,
            review_revision=step.revision,status='PROPOSE',bindings=bindings)
        self.session.add(cycle);w.revision+=1
        self.partial._audit(w,'automatic_correction_authorized',actor,{'cycle_id':cycle.id,'maximum_extra_calls':2})
        return cycle

    def _current(self,cycle):
        w=self.partial._workflow(cycle.workflow_id)
        bindings=cycle.bindings
        self.partial._lock(w.id,w.revision,'system',allow_segment=True)
        plan=self.partial._plan(w.id)
        if plan.id!=bindings['plan_id'] or fingerprint(plan.payload)!=bindings['plan_hash']:
            raise ValueError('approved plan changed')
        if self.partial._manifest(w,bindings['start'],bindings['end'])!=bindings['manifest']:
            raise ValueError('bound chapter or summary changed')
        if approved_through(self.session,w.id)>=bindings['start']:
            raise ValueError('chapter already approved')
        segment=active_segment(self.session,w.id)
        if (segment.id if segment else None)!=bindings['segment_id']:
            raise ValueError('review scope changed')
        if segment:self.partial._verify(segment)
        review=self.session.get(WorkflowArtifact,bindings['review_id'])
        step=self.session.get(WorkflowStep,cycle.review_step_id)
        if not review or fingerprint(review.payload)!=bindings['review_hash'] or step.active_artifact_id!=review.id:
            raise ValueError('review changed')
        return w,plan,segment

    def validate(self,cycle_id,proposal,*,allow_narrative=False):
        cycle=self.session.get(CorrectionCycle,cycle_id)
        if not cycle:return ['correction cycle missing']
        try:
            w,plan,_=self._current(cycle)
            if cycle.applied or not proposal.corrections or proposal.unresolved_reasons:
                raise ValueError('already applied or unresolved proposal')
            identity_allowed=allow_narrative or cycle.bindings.get('identity_confirmation')==fingerprint(proposal.model_dump(mode='json'))
            seen=set()
            for change in proposal.corrections:
                old_name,new_name=name_edit(change.old_value,change.new_value)
                if not identity_allowed:
                    from ainovel.models import CharacterEntity
                    identities=self.session.scalars(select(CharacterEntity.id).where(
                        CharacterEntity.project_id==w.project_id,CharacterEntity.name==new_name).limit(2)).all()
                    if len(identities)>1:
                        raise ValueError('same-name characters require author identity confirmation')
                if (change.summary_id,change.path) in seen:raise ValueError('duplicate correction target')
                seen.add((change.summary_id,change.path))
                entry=next((e for e in cycle.bindings['manifest']['chapters'] if e['summary_id']==change.summary_id),None)
                if not entry or change.summary_hash!=entry['summary_hash']:raise ValueError('summary binding mismatch')
                summary=self.session.get(WorkflowArtifact,change.summary_id)
                replace_name_leaf(summary.payload,change.path,change.old_value,change.new_value)
                if change.path.split('/')[-1].replace('~1','/').replace('~0','~')!=change.role:
                    raise ValueError('target role is not explicit')
                body=self.session.get(WorkflowArtifact,entry['body_id'])
                if old_name in body.payload['body']:
                    raise ValueError('old name occurs in body; author identity decision required')
                kinds=set()
                for ref in change.evidence:
                    source=body if ref.source_type=='chapter_draft' else plan if ref.source_type=='approved_plan' else None
                    if source is None or ref.source_id!=source.id or ref.content_hash!=source.content_hash or ref.source_version!=source.content_hash:
                        raise ValueError('source identity mismatch')
                    if ref.source_type=='chapter_draft' and ref.field_path!='/body':
                        raise ValueError('chapter evidence must reference body')
                    plan_prefix=f"/chapters/{entry['ordinal']-1}/"
                    if ref.source_type=='approved_plan' and not ref.field_path.startswith(plan_prefix):
                        raise ValueError('plan evidence must reference the same chapter')
                    text=pointer_value(source.payload,ref.field_path)
                    if not isinstance(text,str) or text[ref.start:ref.end]!=ref.quote:
                        raise ValueError('source quote mismatch')
                    full_text=text if ref.source_type=='chapter_draft' else source_text(plan.payload['chapters'][entry['ordinal']-1])
                    if conflicting_role_binding(full_text,change.role,new_name):
                        raise ValueError('explicit role evidence contradicts proposed identity')
                    if not explicit_role_binding(full_text,change.role,new_name,old_name):
                        if not identity_allowed or old_name in full_text or new_name not in ref.quote:
                            raise ValueError('same role identity not explicitly supported')
                    kinds.add(ref.source_type)
                if kinds!={'chapter_draft','approved_plan'}:raise ValueError('body and approved evidence required')
                if change.entity_id is not None:raise ValueError('entity linkage requires author confirmation')
            return []
        except (ValueError,KeyError,IndexError,TypeError) as error:
            return [str(error)]

    @transactional
    def apply(self,cycle_id,proposal,expected_revision):
        self.session.execute(update(CorrectionCycle).where(CorrectionCycle.id==cycle_id).values(revision=CorrectionCycle.revision))
        self.session.expire_all()
        cycle=self.session.get(CorrectionCycle,cycle_id)
        if not cycle or type(expected_revision) is not int or cycle.revision!=expected_revision or cycle.applied:
            raise ValueError('stale correction')
        reasons=self.validate(cycle_id,proposal)
        if reasons:raise ValueError('; '.join(reasons))
        w,plan,segment=self._current(cycle)
        payloads={}
        for change in proposal.corrections:
            old=self.session.get(WorkflowArtifact,change.summary_id)
            payloads[old.id]=replace_name_leaf(payloads.get(old.id,old.payload),change.path,change.old_value,change.new_value)
        new_ids=[]
        for old_id,payload in payloads.items():
            old=self.session.get(WorkflowArtifact,old_id)
            new=WorkflowArtifact(id=str(uuid4()),workflow_id=w.id,step_id=old.step_id,kind=old.kind,
                ordinal=old.ordinal,text_content=payload['summary'],payload=payload,
                content_hash=sha256(payload['summary'].encode()).hexdigest())
            self.session.add(new);self.session.flush()
            step=self.session.get(WorkflowStep,old.step_id);step.active_artifact_id=new.id;step.revision+=1
            from ainovel.models import CharacterObservationRecord, AuditEvent
            if old.payload.get('character_observations')!=payload.get('character_observations'):
                raise ValueError('correction cannot change character observations')
            for person in self.session.scalars(select(CharacterObservationRecord).where(
                    CharacterObservationRecord.workflow_id==w.id,CharacterObservationRecord.summary_id==old.id,
                    CharacterObservationRecord.status.in_(('CANDIDATE','PENDING')),
                    CharacterObservationRecord.chapter_id.is_(None))):
                person.summary_id=new.id;person.revision+=1
                self.session.add(AuditEvent(id=str(uuid4()),project_id=w.project_id,entity_type='character_observation',
                    entity_id=person.id,action='character_summary_rebound',actor='system',
                    details={'old_summary_id':old.id,'new_summary_id':new.id,'body_id':person.body_id}))
            self.session.execute(update(ContextSource).where(ContextSource.source_id==old.id,
                ContextSource.state_scope==f'workflow:{w.id}').values(state_scope=f'archived:{cycle.id}'))
            self.session.flush()
            from ainovel.services.context import ContextIndexService
            ContextIndexService(self.session).index_workflow_artifact(new.id,_commit=False)
            new_ids.append(new.id)
        if segment:
            segment.artifact_manifest={**segment.artifact_manifest,
                **self.partial._manifest(w,segment.start_ordinal,segment.end_ordinal)}
            segment.review_artifact_id=None;segment.revision+=1
        # Results after this review range relied on the prior summaries. Preserve
        # their artifacts, but require new validation/summary before approval.
        suffix=list(self.session.scalars(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,
            WorkflowStep.ordinal>cycle.bindings['end'],WorkflowStep.kind.in_(('VALIDATING_CHAPTER','SUMMARIZING')),
            WorkflowStep.status.in_(('COMPLETED','PAUSED'))).order_by(WorkflowStep.position)))
        stale_ids=[s.active_artifact_id for s in suffix if s.active_artifact_id]
        for downstream in suffix:
            # A previously failed downstream step must become claimable too.
            # Keep its attempt counts: preflight will pause and require a fresh
            # author grant if those attempts have already been exhausted.
            downstream.active_artifact_id=None;downstream.status='PENDING';downstream.revision+=1
        self.session.execute(update(ContextSource).where(ContextSource.source_id.in_(stale_ids),
            ContextSource.state_scope==f'workflow:{w.id}').values(state_scope=f'archived:{cycle.id}'))
        if suffix:
            from ainovel.services.character_memory import CharacterMemoryService
            bodies=list(self.session.scalars(select(WorkflowArtifact.id).where(WorkflowArtifact.workflow_id==w.id,
                WorkflowArtifact.ordinal>cycle.bindings['end'],WorkflowArtifact.kind=='chapter_draft')))
            CharacterMemoryService(self.session).invalidate(bodies,'system')
            if segment:segment.resume_position=min(segment.resume_position,suffix[0].position)
            self.partial._audit(w,'correction_downstream_checks_invalidated','system',
                {'cycle_id':cycle.id,'step_ids':[s.id for s in suffix]})
        review_step=self.session.get(WorkflowStep,cycle.review_step_id)
        review_step.active_artifact_id=None;review_step.status='PAUSED';review_step.revision+=1
        cycle.proposal=proposal.model_dump(mode='json');cycle.applied=True;cycle.status='RECHECK';cycle.revision+=1
        w.status='PAUSED_AUTHOR_CONFIRMATION';w.revision+=1
        self.partial._audit(w,'automatic_correction_applied','system',{'cycle_id':cycle.id,'new_summary_ids':new_ids})
        return new_ids
