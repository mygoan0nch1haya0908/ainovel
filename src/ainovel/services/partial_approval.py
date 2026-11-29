"""Author-controlled contiguous approval checkpoints; original plans stay immutable."""
from copy import deepcopy
from dataclasses import dataclass
from functools import wraps
from hashlib import sha256
import json
from uuid import uuid4

from sqlalchemy import select, update, func, inspect
from ainovel.models import (GenerationWorkflow, WorkflowStep, WorkflowArtifact, NovelProject,
    WorkflowApprovalSegment, ApprovedWorkflowChapter, ProjectLLMClaim, ModelAttempt, AuditEvent)
from ainovel.agents.contracts import ChapterSummaryDelta
from ainovel.services.counting import count_visible_characters

OPEN_SEGMENTS = ('PREPARING', 'AWAITING_REVIEW')
AUTHOR_PAUSES = {'PAUSED_ATTEMPTS', 'PAUSED_PROVIDER', 'PAUSED_AUTHOR_CONFIRMATION', 'PAUSED_REVIEW'}


def fingerprint(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def transactional(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        try:
            result = method(self, *args, **kwargs)
            self.session.commit()
            return result
        except Exception:
            self.session.rollback()
            raise
    return wrapped


def active_segment(session, workflow_id):
    # Migration tests intentionally run the original workflow against older schemas.
    if not inspect(session.bind).has_table('workflow_approval_segments'):
        return None
    return session.scalar(select(WorkflowApprovalSegment).where(
        WorkflowApprovalSegment.workflow_id == workflow_id,
        WorkflowApprovalSegment.status.in_(OPEN_SEGMENTS)))


def approved_through(session, workflow_id):
    if not inspect(session.bind).has_table('approved_workflow_chapters'):
        return 0
    rows = list(session.scalars(select(ApprovedWorkflowChapter.original_ordinal).where(
        ApprovedWorkflowChapter.workflow_id == workflow_id).order_by(ApprovedWorkflowChapter.original_ordinal)))
    if rows != list(range(1, len(rows) + 1)):
        raise ValueError('non-contiguous approved chapters')
    return len(rows)


def original_ordinal(session, chapter):
    if inspect(session.bind).has_table('approved_workflow_chapters'):
        ordinal=session.scalar(select(ApprovedWorkflowChapter.original_ordinal).where(ApprovedWorkflowChapter.chapter_id==chapter.id))
        if ordinal is not None:
            return ordinal
    return chapter.ordinal


def segment_for_batch(session, batch_id):
    if not inspect(session.bind).has_table('workflow_approval_segments'):
        return None
    return session.scalar(select(WorkflowApprovalSegment).where(WorkflowApprovalSegment.batch_id==batch_id))


def has_segments(session, workflow_id):
    return inspect(session.bind).has_table('workflow_approval_segments') and session.scalar(
        select(WorkflowApprovalSegment.id).where(WorkflowApprovalSegment.workflow_id==workflow_id).limit(1)) is not None


def legacy_batch(session, workflow_id):
    from ainovel.models import WritingBatch
    query=select(WritingBatch).where(WritingBatch.source_workflow_id==workflow_id)
    superseded=select(AuditEvent.details['rejected_batch_id'].as_string()).where(
        AuditEvent.entity_id==workflow_id,AuditEvent.action=='creation_adjustment_undone',
        AuditEvent.details['rejected_batch_id'].as_string().is_not(None))
    query=query.where(WritingBatch.id.not_in(superseded))
    if inspect(session.bind).has_table('workflow_approval_segments'):
        query=query.where(~select(WorkflowApprovalSegment.id).where(WorkflowApprovalSegment.batch_id==WritingBatch.id).exists())
    return session.scalars(query).one_or_none()


@dataclass(frozen=True)
class PartialApprovalEligibility:
    approved_through: int
    readable_through: int
    approvable_through: int
    blockers: tuple[str, ...]
    revision: int


class PartialApprovalService:
    def __init__(self, session):
        self.session = session

    def _workflow(self, workflow_id):
        w = self.session.get(GenerationWorkflow, workflow_id)
        if not w:
            raise ValueError('workflow not found')
        return w

    def _artifact(self, workflow_id, kind, ordinal):
        from ainovel.workflows.orchestrator import WorkflowOrchestrator
        return WorkflowOrchestrator._active_artifact_for_ordinal(self.session, workflow_id, kind, ordinal)

    def _plan(self, workflow_id):
        from ainovel.workflows.orchestrator import WorkflowOrchestrator
        return WorkflowOrchestrator._plan_artifact(self.session, workflow_id)

    def _lock(self, workflow_id, revision, actor, *, allow_segment=False, require_plan=True, allow_context_pause=False):
        from ainovel.services.workflows import WorkflowService
        if not isinstance(actor, str) or not actor.strip():
            raise ValueError('author required')
        self.session.execute(update(GenerationWorkflow).where(GenerationWorkflow.id == workflow_id).values(revision=GenerationWorkflow.revision))
        self.session.expire_all()
        w = self._workflow(workflow_id)
        p = self.session.get(NovelProject, w.project_id)
        allowed_pauses = AUTHOR_PAUSES | ({'PAUSED_CONTEXT_OVERFLOW'} if allow_context_pause else set())
        if (type(revision) is not int or w.revision != revision or w.status not in allowed_pauses
                or p.active_workflow_id != w.id or p.active_batch_id
                or not WorkflowService(self.session)._inputs_are_current(w,p)):
            raise ValueError('workflow or inputs changed')
        self._assert_idle(w)
        if not allow_segment and active_segment(self.session, w.id):
            raise ValueError('an approval segment is pending')
        if require_plan:
            self._plan(w.id)
        return w

    def _assert_idle(self, w):
        if self.session.get(ProjectLLMClaim, w.project_id) or self.session.scalar(select(WorkflowStep.id).where(
                WorkflowStep.workflow_id == w.id, WorkflowStep.status == 'RUNNING')):
            raise ValueError('model request still running')
        if self.session.scalar(select(ModelAttempt.id).join(WorkflowStep).where(
                WorkflowStep.workflow_id == w.id, ModelAttempt.status == 'RUNNING')):
            raise ValueError('model attempt still running')

    def eligibility(self, workflow_id):
        w = self._workflow(workflow_id)
        approved = approved_through(self.session, w.id)
        readable = approvable = approved
        blockers = []
        for ordinal in range(approved + 1, w.requested_chapters + 1):
            body = self._artifact(w.id, 'chapter_draft', ordinal)
            if not body or not 4500 <= count_visible_characters(body.payload.get('body','')) <= 6000:
                break
            if sha256(body.payload['body'].encode()).hexdigest() != body.content_hash:
                break
            if w.generation_version == 2:
                from ainovel.services.draft_repair import coverage_is_valid
                step=self.session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,WorkflowStep.kind=='VALIDATING_CHAPTER',WorkflowStep.ordinal==ordinal))
                proof=self.session.scalar(select(WorkflowArtifact).where(WorkflowArtifact.step_id==step.id,
                    WorkflowArtifact.kind=='chapter_coverage').order_by(WorkflowArtifact.created_at.desc(),WorkflowArtifact.id.desc())) if step else None
                if not step or step.status!='COMPLETED' or not proof or not coverage_is_valid(self.session,step,proof.payload):
                    break
            readable=ordinal
            from ainovel.services.creation_first import open_blockers
            if open_blockers(self.session,w.id,through=ordinal):
                blockers.append(f'第 {ordinal} 章包含未决剧情，请先在作者介入中心处理')
                continue
            summary=self._artifact(w.id,'chapter_summary_delta',ordinal)
            try:
                if summary is None:
                    raise ValueError('missing summary')
                from ainovel.services.character_memory import parse_summary
                parse_summary(summary.payload)
                if sha256(summary.payload['summary'].encode()).hexdigest()!=summary.content_hash:
                    raise ValueError('summary hash mismatch')
            except ValueError:
                blockers.append(f'第 {ordinal} 章缺少合法摘要与状态变化')
                continue
            if approvable==ordinal-1:
                approvable=ordinal
        return PartialApprovalEligibility(approved,readable,approvable,tuple(blockers),w.revision)

    def _manifest(self,w,start,end):
        entries=[]
        for ordinal in range(start,end+1):
            body=self._artifact(w.id,'chapter_draft',ordinal)
            summary=self._artifact(w.id,'chapter_summary_delta',ordinal)
            if body is None or summary is None:
                raise ValueError('missing chapter or summary')
            entries.append({'ordinal':ordinal,'body_id':body.id,'body_hash':fingerprint(body.payload),
                            'summary_id':summary.id,'summary_hash':fingerprint(summary.payload)})
        return {'chapters':entries}

    def _audit(self,w,action,actor,details):
        self.session.add(AuditEvent(id=str(uuid4()),project_id=w.project_id,entity_type='generation_workflow',entity_id=w.id,
            action=action,actor=actor,details=details))

    @transactional
    def confirm_summary(self,workflow_id,ordinal,expected_revision,body_hash,summary,state_delta,actor,*,confirm_no_changes=False,
                        _recovery_attempt_id=None,_author_names=None,_local_recovery=False):
        w=self._lock(workflow_id,expected_revision,actor)
        if _author_names and (actor!='author' or _recovery_attempt_id is not None):
            raise ValueError('name attribution requires explicit author confirmation')
        e=self.eligibility(w.id)
        if type(ordinal) is not int or not e.approved_through<ordinal<=e.readable_through:
            raise ValueError('chapter not eligible')
        body=self._artifact(w.id,'chapter_draft',ordinal)
        if body.content_hash!=body_hash or not isinstance(state_delta,dict) or (not state_delta and confirm_no_changes is not True):
            raise ValueError('body changed or state changes not explicitly confirmed')
        if _recovery_attempt_id is not None:
            from ainovel.services.memory_first import MemoryFirstService
            saved=MemoryFirstService(self.session).recovery(w.id,ordinal)
            if (actor!='system' or not saved or saved['attempt_id']!=_recovery_attempt_id or summary!=''
                    or state_delta!={'_memory_version':1,**saved['patch']}):
                raise ValueError('recovery must revalidate the unchanged saved response')
        from ainovel.agents.memory_first import is_memory_patch
        local_report=None
        if _local_recovery:
            if _recovery_attempt_id is None:raise ValueError('local recovery requires saved attempt')
            from ainovel.services.memory_first import MemoryFirstService
            saved,local_result,local_report=MemoryFirstService(self.session).local_recovery(w.id,ordinal)
            payload=local_result.model_dump(mode='json')
        elif is_memory_patch(state_delta):
            from ainovel.services.memory_first import MemoryFirstService
            if not state_delta.get('changes') and confirm_no_changes is not True:
                raise ValueError('confirm unchanged chapter explicitly')
            names=_author_names or {}
            if any(type(i) is not int or not 0<=i<len(state_delta['changes']) or not isinstance(n,str)
                   or not 2<=len(n)<=60 or state_delta['changes'][i]['module']!='CHARACTERS' for i,n in names.items()):
                raise ValueError('invalid name confirmation')
            payload=MemoryFirstService(self.session).materialize(w.id,ordinal,{'changes':state_delta['changes']},author_names=names).model_dump(mode='json')
        else:
            payload=ChapterSummaryDelta.model_validate({'summary':summary,'state_delta':state_delta}).model_dump(mode='json')
        fingerprint(payload)  # Reject non-finite JSON before persistence.
        step=self.session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,WorkflowStep.kind=='SUMMARIZING',WorkflowStep.ordinal==ordinal))
        if not step or step.status=='RUNNING' or step.lease_owner:
            raise ValueError('summary step unavailable')
        if _recovery_attempt_id is not None and step.position!=w.current_position:
            raise ValueError('recovery is limited to the current paused step')
        artifact=WorkflowArtifact(id=str(uuid4()),workflow_id=w.id,step_id=step.id,kind='chapter_summary_delta',ordinal=ordinal,
            text_content=payload['summary'],payload=payload,visible_char_count=None,content_hash=sha256(payload['summary'].encode()).hexdigest())
        self.session.add(artifact)
        if local_report is not None:
            MemoryFirstService(self.session).record_recovery(w,ordinal,artifact,saved,local_report)
            from ainovel.services.creation_first import chapter_conflicts,store_interventions
            store_interventions(self.session,w,step,artifact,body.content_hash,chapter_conflicts(self.session,w.id,ordinal))
        step.active_artifact_id=artifact.id;step.status='COMPLETED';step.revision+=1
        if is_memory_patch(state_delta):
            self.session.flush()
            from ainovel.services.character_memory import CharacterMemoryService, character_snapshot
            if character_snapshot(self.session,w.id):
                confirmed={}
                for i,name in (_author_names or {}).items():
                    confirmed.setdefault(state_delta['changes'][i]['subject'],[]).append(name)
                CharacterMemoryService(self.session).register(artifact.id,_confirmed_names=confirmed)
        if w.current_position==step.position:
            # Author/local completion must leave the next step resumable, just as
            # a successful manual model retry does. Do not reset its attempts.
            held=self.session.execute(update(WorkflowStep).where(
                WorkflowStep.workflow_id==w.id,WorkflowStep.position==step.position+1,
                WorkflowStep.status=='PENDING',WorkflowStep.lease_owner.is_(None),
                WorkflowStep.active_artifact_id.is_(None)).values(
                    status='PAUSED',revision=WorkflowStep.revision+1))
            if held.rowcount!=1:
                raise ValueError('next step changed during summary completion')
            w.current_position+=1
            w.last_error_code=None;w.last_error_detail=None
        w.status='PAUSED_AUTHOR_CONFIRMATION';w.revision+=1
        details={'ordinal':ordinal,'body_id':body.id,'body_hash':body.content_hash,
            'summary_artifact_id':artifact.id,'summary_payload_hash':fingerprint(payload),'confirmed_no_changes':not state_delta}
        if _author_names:
            details['name_confirmations']=[{'index':i,'subject':state_delta['changes'][i]['subject'],'quoted_name':name}
                                           for i,name in _author_names.items()]
        if _recovery_attempt_id is not None:
            w.last_error_code=None;w.last_error_detail=None
            details.update(source_attempt_id=_recovery_attempt_id,quote_repairs=(
                [i+1 for i in local_report['repaired_indices']] if local_report is not None else
                [i+1 for i,(old,new) in enumerate(zip(state_delta['changes'],payload['state_delta']['changes'])) if old['quote']!=new['quote']]))
        self._audit(w,'memory_evidence_recovered' if _recovery_attempt_id is not None else 'author_summary_confirmed',actor,details)
        return artifact

    @transactional
    def prepare(self,workflow_id,end_ordinal,expected_revision,actor):
        w=self._lock(workflow_id,expected_revision,actor)
        e=self.eligibility(w.id)
        if type(end_ordinal) is not int or not e.approved_through<end_ordinal<=e.approvable_through:
            raise ValueError('selected contiguous chapters need summaries and checks')
        segment=WorkflowApprovalSegment(id=str(uuid4()),workflow_id=w.id,start_ordinal=e.approved_through+1,end_ordinal=end_ordinal,
            status='PREPARING',revision=1,plan_hash=self._plan(w.id).content_hash,
            artifact_manifest=self._manifest(w,e.approved_through+1,end_ordinal),resume_position=w.current_position)
        self.session.add(segment)
        w.status='PAUSED_AUTHOR_CONFIRMATION';w.revision+=1
        self._audit(w,'partial_review_prepared',actor,{'segment_id':segment.id,'start':segment.start_ordinal,'end':end_ordinal})
        return segment

    @transactional
    def handoff_remaining_review(self, workflow_id):
        """Within an authorized run, scope final review to the unapproved suffix."""
        from ainovel.services.creation_first import enabled
        w = self._workflow(workflow_id)
        if not enabled(self.session, w.id) or not has_segments(self.session, w.id):
            return False
        if w.status != 'REVIEWING_BATCH' or active_segment(self.session, w.id):
            return False
        # Acquire the same write lock as author operations before checking state.
        self.session.execute(update(GenerationWorkflow).where(GenerationWorkflow.id == w.id)
            .values(revision=GenerationWorkflow.revision))
        self.session.refresh(w)
        if w.status != 'REVIEWING_BATCH' or active_segment(self.session, w.id):
            return False
        step = self.session.scalar(select(WorkflowStep).where(
            WorkflowStep.workflow_id == w.id, WorkflowStep.position == w.current_position))
        if (not step or step.kind != 'REVIEWING' or step.ordinal is not None
                or step.status != 'PENDING' or step.active_artifact_id or step.lease_owner):
            return False
        self._assert_idle(w)
        eligible = self.eligibility(w.id)
        if (eligible.approvable_through != w.requested_chapters
                or eligible.approved_through >= w.requested_chapters):
            return False
        w.status = 'PAUSED_AUTHOR_CONFIRMATION'
        step.status = 'PAUSED'
        step.revision += 1
        self.session.flush()
        # One transaction; preserve normal input, manifest, cooldown and budget
        # checks. This prepares review, never approves chapters or invokes LLMs.
        segment = type(self).prepare.__wrapped__(self, w.id, w.requested_chapters, w.revision, 'system')
        self.session.flush()
        type(self).start_review.__wrapped__(self, segment.id, segment.revision, 'system')
        self._audit(w, 'remaining_review_handoff', 'system',
                    {'segment_id': segment.id, 'start': segment.start_ordinal, 'end': segment.end_ordinal})
        return True

    def _segment(self,segment_id):
        row=self.session.get(WorkflowApprovalSegment,segment_id)
        if not row:
            raise ValueError('segment not found')
        return row

    def _verify(self,segment):
        w=self._workflow(segment.workflow_id)
        if self._plan(w.id).content_hash!=segment.plan_hash:
            raise ValueError('approved plan changed')
        manifest=self._manifest(w,segment.start_ordinal,segment.end_ordinal)
        if manifest['chapters']!=segment.artifact_manifest['chapters']:
            raise ValueError('chapter or summary changed after review preparation')
        e=self.eligibility(w.id)
        if e.approved_through+1!=segment.start_ordinal or e.approvable_through<segment.end_ordinal:
            raise ValueError('range is no longer eligible')
        return w

    @transactional
    def start_review(self,segment_id,expected_revision,actor):
        segment=self._segment(segment_id)
        w=self._workflow(segment.workflow_id)
        self._lock(w.id,w.revision,actor,allow_segment=True)
        self.session.refresh(segment)
        if segment.status!='PREPARING' or type(expected_revision) is not int or segment.revision!=expected_revision:
            raise ValueError('stale review authorization')
        self._verify(segment)
        from ainovel.services.llm_diagnostics import enforce_cooldown
        from ainovel.services.workflows import WorkflowService
        enforce_cooldown(self.session,w.id,WorkflowService(self.session).clock.now())
        if segment.artifact_manifest.get('review_step_id'):
            raise ValueError('review already dispatched; resume paused review explicitly')
        # Negative ordinals identify auxiliary steps, never actual chapter ordinals.
        sequence=self.session.scalar(select(func.count()).select_from(WorkflowApprovalSegment).where(WorkflowApprovalSegment.workflow_id==w.id))
        position=self.session.scalar(select(func.max(WorkflowStep.position)).where(WorkflowStep.workflow_id==w.id))+1
        review=WorkflowStep(id=str(uuid4()),workflow_id=w.id,kind='REVIEWING',ordinal=-sequence,position=position,status='PENDING',attempt_count=0,protocol_failure_count=0,revision=1)
        candidate=WorkflowStep(id=str(uuid4()),workflow_id=w.id,kind='CREATING_CANDIDATE_BATCH',ordinal=-sequence,position=position+1,status='PENDING',attempt_count=0,protocol_failure_count=0,revision=1)
        self.session.add_all([review,candidate])
        segment.artifact_manifest={**segment.artifact_manifest,'review_step_id':review.id,'candidate_step_id':candidate.id}
        segment.revision+=1
        w.status='REVIEWING_BATCH';w.current_position=position;w.revision+=1
        self._audit(w,'partial_review_authorized',actor,{'segment_id':segment.id,'review_step_id':review.id})
        return w

    def review_input(self,segment_id):
        segment=self._segment(segment_id);w=self._verify(segment)
        plan=deepcopy(self._plan(w.id).payload)
        plan['chapters']=[p for p in plan['chapters'] if segment.start_ordinal<=p['ordinal']<=segment.end_ordinal]
        reports=[]
        for number in range(segment.start_ordinal,segment.end_ordinal+1):
            body=self._artifact(w.id,'chapter_draft',number);summary=self._artifact(w.id,'chapter_summary_delta',number)
            from ainovel.workflows.orchestrator import WorkflowOrchestrator
            reports.append({'ordinal':number,'title':body.payload['title'],
                'summary':summary.payload['summary'],'state_delta':deepcopy(summary.payload['state_delta']),
                'visible_char_count':body.visible_char_count,
                'validation_results':WorkflowOrchestrator._validation_payload(self.session,body,readonly=True)})
        review_step=self.session.get(WorkflowStep,segment.artifact_manifest['review_step_id'])
        return {'approved_batch_plan':plan,'chapter_reports':reports,
            'evidence':WorkflowOrchestrator._review_evidence_payload(self.session,w,review_step),
            'scope_instruction':'仅审查本次连续章节范围，不因原计划其余章节尚未生成而判失败；不得重排或改写计划。',
            'range':{'start':segment.start_ordinal,'end':segment.end_ordinal}}

    @transactional
    def create_candidate(self,workflow_id,step_id,*,now=None):
        from ainovel.models import WritingBatch, Chapter
        w=self._workflow(workflow_id);segment=active_segment(self.session,w.id)
        if not segment or segment.artifact_manifest.get('candidate_step_id')!=step_id:
            raise ValueError('candidate step does not match segment')
        self._verify(segment)
        step=self.session.get(WorkflowStep,step_id)
        from ainovel.services.workflows import WorkflowService
        if step.status!='RUNNING' or not step.lease_expires_at or step.lease_expires_at<=(now or WorkflowService(self.session).clock.now()):
            raise ValueError('candidate lease expired')
        review_step=self.session.get(WorkflowStep,segment.artifact_manifest['review_step_id'])
        review=self.session.get(WorkflowArtifact,review_step.active_artifact_id) if review_step.active_artifact_id else None
        if not review or review_step.status!='COMPLETED' or review.payload.get('passed') is not True or review.payload.get('evidence_queries'):
            raise ValueError('range review has not passed')
        p=self.session.get(NovelProject,w.project_id)
        if p.active_workflow_id!=w.id or p.active_batch_id or segment.batch_id:
            raise ValueError('candidate ownership conflict')
        batch=WritingBatch(id=str(uuid4()),project_id=w.project_id,source_workflow_id=w.id,
            base_outline_version_id=w.base_outline_version_id,sequence_number=p.next_batch_sequence,
            planned_chapters=segment.end_ordinal-segment.start_ordinal+1,status='ready_for_review')
        self.session.add(batch);self.session.flush()
        for local,original in enumerate(range(segment.start_ordinal,segment.end_ordinal+1),1):
            body=self._artifact(w.id,'chapter_draft',original);summary=self._artifact(w.id,'chapter_summary_delta',original)
            self.session.add(Chapter(id=str(uuid4()),batch_id=batch.id,project_id=w.project_id,ordinal=local,
                title=body.payload['title'],body=body.payload['body'],visible_char_count=body.visible_char_count,
                status='candidate',state_delta=deepcopy(summary.payload['state_delta']),revision=1))
        p.active_batch_id=batch.id;p.next_batch_sequence+=1
        segment.batch_id=batch.id;segment.review_artifact_id=review.id;segment.status='AWAITING_REVIEW';segment.revision+=1
        step.status='COMPLETED';step.lease_owner=None;step.lease_expires_at=None;step.revision+=1
        w.candidate_batch_id=batch.id;w.status='AWAITING_CONTENT_APPROVAL';w.revision+=1
        self._audit(w,'partial_candidate_created','system',{'segment_id':segment.id,'batch_id':batch.id})
        return w

    def validate_approval(self,segment,batch):
        from ainovel.models import Chapter
        from ainovel.services.workflows import WorkflowService
        self.session.execute(update(GenerationWorkflow).where(GenerationWorkflow.id==segment.workflow_id).values(revision=GenerationWorkflow.revision))
        self.session.expire_all()
        w=self._verify(segment)
        self._assert_idle(w)
        p=self.session.get(NovelProject,w.project_id)
        if (segment.status!='AWAITING_REVIEW' or w.status!='AWAITING_CONTENT_APPROVAL'
                or p.active_workflow_id!=w.id or p.active_batch_id!=batch.id or w.candidate_batch_id!=batch.id
                or not WorkflowService(self.session)._inputs_are_current(w,p)):
            raise ValueError('partial approval conflict')
        review=self.session.get(WorkflowArtifact,segment.review_artifact_id)
        if not review or review.payload.get('passed') is not True or review.payload.get('evidence_queries'):
            raise ValueError('review proof missing')
        chapters=list(self.session.scalars(select(Chapter).where(Chapter.batch_id==batch.id).order_by(Chapter.ordinal)))
        if len(chapters)!=segment.end_ordinal-segment.start_ordinal+1:
            raise ValueError('wrong range size')
        for chapter,entry in zip(chapters,segment.artifact_manifest['chapters']):
            body=self.session.get(WorkflowArtifact,entry['body_id']);summary=self.session.get(WorkflowArtifact,entry['summary_id'])
            if (chapter.title!=body.payload['title'] or chapter.body!=body.payload['body']
                    or chapter.state_delta!=summary.payload['state_delta'] or chapter.visible_char_count!=count_visible_characters(chapter.body)):
                raise ValueError('candidate changed; repeat coverage and review before approval')

    def apply_segment_progress(self,segment,batch,chapters,first_number,actor):
        from ainovel.models import StageWorkflow, StoryStage, StageWorkflowNode
        from ainovel.services.stages import StageService
        w=self._workflow(segment.workflow_id)
        mapping=self.session.get(StageWorkflow,w.id)
        if mapping:
            stage=self.session.get(StoryStage,mapping.stage_id)
            version=StageService(self.session).roadmap(mapping.roadmap_id)
            nodes=list(self.session.scalars(select(StageWorkflowNode).where(StageWorkflowNode.workflow_id==w.id,
                StageWorkflowNode.ordinal.between(segment.start_ordinal,segment.end_ordinal)).order_by(StageWorkflowNode.ordinal)))
            if (stage.approved_roadmap_id!=mapping.roadmap_id
                    or not StageService(self.session)._inputs_current(stage,version,check_revision=False)
                    or stage.confirmed_chapters!=mapping.confirmed_start+segment.start_ordinal-1
                    or [n.book_ordinal for n in nodes]!=list(range(first_number,first_number+len(chapters)))
                    or [n.stage_ordinal for n in nodes]!=list(range(stage.confirmed_chapters+1,stage.confirmed_chapters+len(chapters)+1))):
                raise ValueError('stage partial approval conflict')
            stage.confirmed_chapters+=len(chapters);stage.revision+=1
        for original,chapter in zip(range(segment.start_ordinal,segment.end_ordinal+1),chapters):
            self.session.add(ApprovedWorkflowChapter(workflow_id=w.id,original_ordinal=original,chapter_id=chapter.id,segment_id=segment.id))
        segment.status='APPROVED';segment.revision+=1
        self.session.flush()

    def finish_approval(self,segment,actor):
        w=self._workflow(segment.workflow_id)
        p=self.session.get(NovelProject,w.project_id)
        w.candidate_batch_id=None;w.revision+=1;w.last_error_code=w.last_error_detail=None
        w.status='COMPLETED' if segment.end_ordinal==w.requested_chapters else 'PAUSED_AUTHOR_CONFIRMATION'
        if w.status=='COMPLETED':
            p.active_workflow_id=None
        else:
            next_step=self.session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,WorkflowStep.ordinal>segment.end_ordinal,
                WorkflowStep.ordinal<=w.requested_chapters,WorkflowStep.kind.in_(('WRITING','VALIDATING_CHAPTER','SUMMARIZING')),
                WorkflowStep.status!='COMPLETED').order_by(WorkflowStep.position))
            w.current_position=next_step.position if next_step else segment.resume_position
            if next_step and next_step.status=='PENDING':
                next_step.status='PAUSED';next_step.revision+=1
            if next_step:
                from ainovel.services.workflows import MAX_STEP_ATTEMPTS
                used=next_step.protocol_failure_count if w.generation_version==2 and next_step.kind=='WRITING' else next_step.attempt_count
                if used>=MAX_STEP_ATTEMPTS:
                    w.status='PAUSED_ATTEMPTS'
        self._audit(w,'partial_chapters_approved',actor,{'segment_id':segment.id,'batch_id':segment.batch_id,'through':segment.end_ordinal})

    def approve(self,segment_id,expected_revision,actor):
        from ainovel.services.batches import BatchService
        segment,w=self._decision_lock(segment_id,expected_revision,actor)
        if type(expected_revision) is not int or segment.revision!=expected_revision or segment.status!='AWAITING_REVIEW':
            raise ValueError('stale approval')
        return BatchService(self.session).approve(segment.batch_id,w.base_outline_version_id,actor)

    @transactional
    def resume_remaining(self,workflow_id,expected_revision,actor):
        from ainovel.services.workflows import WorkflowService
        w=self._lock(workflow_id,expected_revision,actor)
        through=approved_through(self.session,w.id)
        if not 0<through<w.requested_chapters:
            raise ValueError('no partially approved remainder')
        step=self.session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,
            WorkflowStep.position==w.current_position))
        if not step or step.ordinal is None or step.ordinal<=through or step.kind not in ('WRITING','VALIDATING_CHAPTER','SUMMARIZING'):
            raise ValueError('remaining chapters ready; prepare their review instead')
        return WorkflowService(self.session).resume(w.id)

    def _decision_lock(self,segment_id,revision,actor):
        if not isinstance(actor,str) or not actor.strip():
            raise ValueError('author required')
        segment=self._segment(segment_id)
        self.session.execute(update(GenerationWorkflow).where(GenerationWorkflow.id==segment.workflow_id).values(revision=GenerationWorkflow.revision))
        self.session.expire_all()
        segment=self._segment(segment_id);w=self._workflow(segment.workflow_id)
        p=self.session.get(NovelProject,w.project_id)
        if type(revision) is not int or segment.revision!=revision or p.active_workflow_id!=w.id:
            raise ValueError('stale segment decision')
        self._assert_idle(w)
        return segment,w

    def _close_segment(self,segment,w,status,reason,actor):
        from ainovel.services.batches import BatchService
        if segment.status not in OPEN_SEGMENTS:
            raise ValueError('segment is already decided')
        if segment.batch_id:
            BatchService(self.session)._reject_in_transaction(segment.batch_id,reason)
        from ainovel.services.character_memory import CharacterMemoryService
        body_ids=[item['body_id'] for item in segment.artifact_manifest['chapters']]
        CharacterMemoryService(self.session).invalidate(body_ids,actor)
        segment.status=status;segment.revision+=1
        segment.artifact_manifest={**segment.artifact_manifest,'author_feedback':reason}
        w.candidate_batch_id=None;w.current_position=segment.resume_position
        w.status='PAUSED_AUTHOR_CONFIRMATION';w.revision+=1
        step=self.session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,WorkflowStep.position==w.current_position))
        if step and step.status=='PENDING':
            step.status='PAUSED';step.revision+=1
        self._audit(w,'partial_'+status.lower(),actor,{'segment_id':segment.id,'reason':reason})
        return w

    @transactional
    def cancel(self,segment_id,expected_revision,actor):
        segment,w=self._decision_lock(segment_id,expected_revision,actor)
        return self._close_segment(segment,w,'CANCELLED','作者取消本次分段审阅',actor)

    @transactional
    def reject(self,segment_id,expected_revision,reason,actor):
        if not isinstance(reason,str) or not reason.strip():
            raise ValueError('rejection reason required')
        segment,w=self._decision_lock(segment_id,expected_revision,actor)
        return self._close_segment(segment,w,'REJECTED',reason.strip(),actor)

    @transactional
    def revise(self,segment_id,expected_revision,workflow_revision,actor):
        from ainovel.models import ChapterDraftRepair, ContextSource
        segment,w=self._decision_lock(segment_id,expected_revision,actor)
        self._lock(w.id,workflow_revision,actor)
        if segment.status!='REJECTED' or segment.artifact_manifest.get('revision_prepared'):
            raise ValueError('revision unavailable')
        if approved_through(self.session,w.id)>=segment.start_ordinal:
            raise ValueError('cannot revise approved prefix')
        # Keep every artifact and attempt; detach only the now-stale active proof.
        steps=list(self.session.scalars(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,
            WorkflowStep.ordinal>=segment.start_ordinal,WorkflowStep.kind.in_(('WRITING','VALIDATING_CHAPTER','SUMMARIZING'))).order_by(WorkflowStep.position)))
        invalidated_ids=[step.active_artifact_id for step in steps if step.active_artifact_id]
        from ainovel.services.character_memory import CharacterMemoryService
        CharacterMemoryService(self.session).invalidate(invalidated_ids,actor)
        # Retain historical packet references, but remove superseded proofs from
        # the live workflow retrieval scope. Official memories are untouched.
        self.session.execute(update(ContextSource).where(
            ContextSource.state_scope==f'workflow:{w.id}',
            ContextSource.source_id.in_(invalidated_ids),
        ).values(state_scope=f'archived:{segment.id}'))
        for step in steps:
            step.active_artifact_id=None;step.status='PENDING';step.revision+=1
            if step.kind=='WRITING':
                repair=self.session.scalar(select(ChapterDraftRepair).where(ChapterDraftRepair.writing_step_id==step.id))
                if repair:
                    repair.repair_pending=True;repair.draft_revision+=1
        steps[0].status='PAUSED';w.current_position=steps[0].position
        w.status='PAUSED_AUTHOR_CONFIRMATION';w.revision+=1
        segment.artifact_manifest={**segment.artifact_manifest,'revision_prepared':True}
        segment.revision+=1
        self._audit(w,'partial_revision_prepared',actor,{'segment_id':segment.id,'from_ordinal':segment.start_ordinal,
            'feedback':segment.artifact_manifest['author_feedback'],'invalidated_step_ids':[s.id for s in steps]})
        return w

    @transactional
    def retry_summary(self,workflow_id,ordinal,expected_revision,actor):
        from ainovel.services.workflows import WorkflowService
        from ainovel.services.llm_diagnostics import enforce_cooldown
        w=self._lock(workflow_id,expected_revision,actor)
        eligible=self.eligibility(w.id)
        if not eligible.approved_through<ordinal<=eligible.readable_through or self._artifact(w.id,'chapter_summary_delta',ordinal):
            raise ValueError('summary does not need retry')
        step=self.session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_id==w.id,
            WorkflowStep.ordinal==ordinal,WorkflowStep.kind=='SUMMARIZING'))
        if not step or step.active_artifact_id or step.lease_owner or step.lease_expires_at:
            raise ValueError('summary step unavailable')
        service=WorkflowService(self.session)
        enforce_cooldown(self.session,w.id,service.clock.now())
        ib,ob=service._step_token_budget(w,step)
        if w.generation_version==2 and (w.model_calls_used>=w.model_call_limit or
                w.actual_input_tokens+ib>w.total_input_token_limit or w.actual_output_tokens+ob>w.total_output_token_limit):
            raise ValueError('remaining budget insufficient')
        plan=self._plan(w.id)
        self._audit(w,'chapter_retry_authorized',actor,{'step_id':step.id,'ordinal':ordinal,
            'attempt_number':step.attempt_count+1,'plan_id':plan.id,'plan_hash':plan.content_hash,'continue_generation':False})
        step.status='PENDING';step.revision+=1
        w.current_position=step.position;w.status='GENERATING_CHAPTERS';w.revision+=1
        return w
