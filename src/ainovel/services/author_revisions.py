"""Author-requested revisions. Source records are never edited by draft operations."""
from copy import deepcopy
import hashlib
import json
from uuid import uuid4
from datetime import datetime, timezone

from sqlalchemy import select, update
from ainovel.agents.revision_contracts import RevisionDraftInput, RevisionSourceView
from ainovel.models import (AuthorRevision, AuditEvent, Chapter, GenerationWorkflow,
    NovelProject, PlanDecision, WorkflowArtifact, WorkflowStep, WritingBatch,
    StageWorkflow, StoryStage, WorkflowContextPolicy, AuthorRevisionRun)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(',', ':')).encode('utf-8')).hexdigest()


class AuthorRevisionService:
    def __init__(self, session):
        self.session = session

    def get(self, revision_id):
        row = self.session.get(AuthorRevision, revision_id)
        if row is None:
            raise ValueError('revision not found')
        return row

    def source_view(self, project_id, source_workflow_id, source_batch_id=None):
        w = self.session.get(GenerationWorkflow, source_workflow_id)
        p = self.session.get(NovelProject, project_id)
        if w is None or p is None or w.project_id != project_id:
            raise ValueError('source project mismatch')
        step = self.session.scalar(select(WorkflowStep).where(
            WorkflowStep.workflow_id == w.id, WorkflowStep.kind == 'PLANNING'))
        plan = self.session.get(WorkflowArtifact, step.active_artifact_id) if step and step.active_artifact_id else None
        if not plan or step.status != 'COMPLETED' or plan.workflow_id != w.id or plan.kind != 'batch_plan':
            raise ValueError('source plan unavailable')
        if not plan.payload.get('chapters'):
            raise ValueError('source plan is empty')
        chapters, reason, rejection_id = [], '', None
        if source_batch_id:
            batch = self.session.get(WritingBatch, source_batch_id)
            if not batch or batch.project_id != project_id or batch.source_workflow_id != w.id or w.candidate_batch_id != batch.id:
                raise ValueError('source batch mismatch')
            if batch.status not in {'ready_for_review', 'rejected'}:
                raise ValueError('source batch is not revisable')
            from ainovel.services.revision_inheritance import approved_plan_evidence
            approval = approved_plan_evidence(self.session, w.id, plan)
            if approval is None:
                raise ValueError('source plan approval unavailable')
            rows = self.session.scalars(select(Chapter).where(Chapter.batch_id == batch.id).order_by(Chapter.ordinal)).all()
            if len(rows) != w.requested_chapters or [c.ordinal for c in rows] != list(range(1, w.requested_chapters+1)):
                raise ValueError('source chapters incomplete')
            for c in rows:
                if c.project_id != project_id or c.official_chapter_number is not None or c.status not in {'candidate', 'rejected'} or not c.body:
                    raise ValueError('source official or missing chapter')
                chapters.append(dict(id=c.id, ordinal=c.ordinal, title=c.title, body=c.body, state_delta=deepcopy(c.state_delta), content_hash=fingerprint(c.body)))
            event = self.session.scalar(select(AuditEvent).where(AuditEvent.entity_id == batch.id,
                AuditEvent.project_id == project_id, AuditEvent.action == 'batch_rejected').order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc()))
            if event:
                reason, rejection_id = event.details.get('reason', ''), event.id
        elif w.status not in {'AWAITING_PLAN_APPROVAL', 'REJECTED'} or w.candidate_batch_id:
            raise ValueError('source plan is not awaiting approval or rejected')
        else:
            decision = self.session.scalar(select(PlanDecision).where(PlanDecision.workflow_id == w.id,
                PlanDecision.decision == 'rejected').order_by(PlanDecision.created_at.desc(), PlanDecision.id.desc()))
            if decision:
                reason, rejection_id = decision.reason, decision.id
        mapping = self.session.get(StageWorkflow, w.id)
        stage = self.session.get(StoryStage, mapping.stage_id) if mapping else None
        policy = self.session.scalar(select(WorkflowContextPolicy).where(WorkflowContextPolicy.workflow_id == w.id, WorkflowContextPolicy.active.is_(True)))
        baseline = dict(outline_id=p.official_outline_version_id, constitution_id=p.current_constitution_version_id,
            next_chapter=p.next_official_chapter_number, policy_id=policy.id if policy else None,
            stage_id=stage.id if stage else None, stage_revision=stage.revision if stage else None,
            stage_confirmed=stage.confirmed_chapters if stage else None,
            roadmap_id=mapping.roadmap_id if mapping else None, plan_hash=plan.content_hash,
            profile_id=w.model_profile_version_id)
        if source_batch_id:
            baseline['approval_id'] = approval
        if p.official_outline_version_id != w.base_outline_version_id:
            raise ValueError('source outline is stale')
        from ainovel.models import ConstitutionVersion
        started = self.session.scalar(select(AuditEvent).where(AuditEvent.entity_id == w.id,
            AuditEvent.project_id == p.id, AuditEvent.action == 'workflow_started'))
        historical_constitution = started.details.get('constitution_id') if started else None
        if not historical_constitution:
            historical_constitution = self.session.scalar(select(ConstitutionVersion.id).where(
                ConstitutionVersion.project_id == p.id, ConstitutionVersion.author_approved.is_(True),
                ConstitutionVersion.created_at <= w.created_at).order_by(ConstitutionVersion.version_number.desc()))
        if historical_constitution != p.current_constitution_version_id:
            raise ValueError('source constitution is stale or historical proof missing')
        historical_next = started.details.get('next_official_chapter_number') if started else None
        if historical_next is not None and historical_next != p.next_official_chapter_number:
            raise ValueError('source chapter position is stale')
        if historical_next is None and self.session.scalar(select(AuditEvent.id).where(
                AuditEvent.project_id == p.id, AuditEvent.action == 'batch_approved',
                AuditEvent.created_at > w.created_at)):
            raise ValueError('source chapter history is stale')
        if stage and (stage.confirmed_chapters != mapping.confirmed_start or stage.approved_roadmap_id != mapping.roadmap_id):
            raise ValueError('source stage is stale')
        return RevisionSourceView(plan=deepcopy(plan.payload), plan_artifact_id=plan.id,
            chapters=chapters, rejection_reason=reason, rejection_id=rejection_id, baseline=baseline)

    def _snapshot(self, project_id, data):
        view = self.source_view(project_id, data.source_workflow_id, data.source_batch_id)
        if data.kind == 'content' and not set(data.chapter_ordinals).issubset({c['ordinal'] for c in view.chapters}):
            raise ValueError('source chapter selection mismatch')
        return view.model_dump(mode='json')

    def create_draft(self, project_id, data: RevisionDraftInput, actor):
        if not actor.strip():
            raise ValueError('actor required')
        snap = self._snapshot(project_id, data)
        parent = self.session.scalar(select(AuthorRevision.id).where(AuthorRevision.child_workflow_id == data.source_workflow_id))
        row = AuthorRevision(id=str(uuid4()), project_id=project_id, parent_id=parent,
            source_workflow_id=data.source_workflow_id, source_batch_id=data.source_batch_id,
            kind=data.kind, feedback=data.feedback, chapter_ordinals=data.chapter_ordinals,
            changes_plan=data.changes_plan, source_snapshot=snap, source_hash=fingerprint(snap),
            status='DRAFT', revision=1, actor=actor.strip())
        self.session.add(row)
        self.session.commit()
        return row

    def update_draft(self, revision_id, data: RevisionDraftInput, expected_revision, actor):
        row = self.get(revision_id)
        if not actor.strip() or row.status != 'DRAFT':
            raise ValueError('revision is not editable')
        if (data.source_workflow_id, data.source_batch_id, data.kind) != (row.source_workflow_id, row.source_batch_id, row.kind):
            raise ValueError('revision source cannot change')
        snap = self._snapshot(row.project_id, data)
        result = self.session.execute(update(AuthorRevision).where(AuthorRevision.id == row.id,
            AuthorRevision.status == 'DRAFT', AuthorRevision.revision == expected_revision).values(
            feedback=data.feedback, chapter_ordinals=data.chapter_ordinals, changes_plan=data.changes_plan,
            source_snapshot=snap, source_hash=fingerprint(snap), revision=expected_revision+1))
        if result.rowcount != 1:
            self.session.rollback()
            raise ValueError('revision edit conflict')
        self.session.commit()
        self.session.refresh(row)
        return row

    def prepare(self, revision_id, expected_revision, actor, *, submission_token):
        """Atomically release a rejected source and reserve its replacement. No LLM calls."""
        from ainovel.services.workflows import WorkflowService, WorkflowBudgets
        if not actor.strip() or not submission_token or len(submission_token) > 64:
            raise ValueError('actor and submission token required')
        try:
            self.session.expire_all()
            row = self.get(revision_id)
            self.session.execute(update(NovelProject).where(NovelProject.id == row.project_id)
                .values(title=NovelProject.title))
            self.session.expire_all()
            row = self.get(revision_id)
            if row.child_workflow_id:
                if row.submission_token != submission_token:
                    raise ValueError('revision already prepared with another token')
                return self.session.get(GenerationWorkflow, row.child_workflow_id)
            if row.status != 'DRAFT' or row.revision != expected_revision:
                raise ValueError('revision preparation conflict')
            from ainovel.models import ProjectLLMClaim
            if self.session.get(ProjectLLMClaim, row.project_id) is not None:
                raise ValueError('project has an unresolved model request')
            current = self.source_view(row.project_id, row.source_workflow_id, row.source_batch_id)
            if fingerprint(current.model_dump(mode='json')) != row.source_hash:
                raise ValueError('revision source changed; review a new draft')
            if row.kind == 'content' and not row.changes_plan:
                from ainovel.services.revision_inheritance import preflight_reuse
                preflight_reuse(self.session, row)
            source = self.session.get(GenerationWorkflow, row.source_workflow_id)
            project = self.session.get(NovelProject, row.project_id)
            if project.active_workflow_id not in {None, source.id} or project.active_batch_id not in {None, row.source_batch_id}:
                raise ValueError('project has another active task')
            claimed = self.session.execute(update(AuthorRevision).where(
                AuthorRevision.id == row.id, AuthorRevision.status == 'DRAFT',
                AuthorRevision.revision == expected_revision).values(
                    status='PREPARING', submission_token=submission_token,
                    revision=expected_revision + 1))
            if claimed.rowcount != 1:
                raise ValueError('revision preparation conflict')
            workflows = WorkflowService(self.session)
            if row.source_batch_id:
                from ainovel.services.batches import BatchService
                batch = self.session.get(WritingBatch, row.source_batch_id)
                if batch.status == 'ready_for_review':
                    BatchService(self.session)._reject_in_transaction(batch.id, row.feedback)
                if source.status != 'REJECTED':
                    if source.status != 'AWAITING_CONTENT_APPROVAL':
                        raise ValueError('source batch workflow is not revisable')
                    ended = self.session.execute(update(GenerationWorkflow).where(
                        GenerationWorkflow.id == source.id, GenerationWorkflow.status == 'AWAITING_CONTENT_APPROVAL',
                        GenerationWorkflow.revision == source.revision).values(status='REJECTED', revision=source.revision+1))
                    if ended.rowcount != 1:
                        raise ValueError('source batch workflow conflict')
                    self.session.execute(update(NovelProject).where(NovelProject.id == row.project_id,
                        NovelProject.active_workflow_id == source.id).values(active_workflow_id=None))
                    self.session.add(AuditEvent(id=str(uuid4()), project_id=row.project_id,
                        entity_type='workflow', entity_id=source.id, action='workflow_rejected', actor=actor,
                        details={'candidate_batch_id': batch.id, 'revision_id': row.id}))
                    self.session.flush()
            elif source.status == 'AWAITING_PLAN_APPROVAL':
                workflows._reject_plan_in_transaction(source.id, row.feedback, actor)
            elif source.status != 'REJECTED':
                raise ValueError('source is no longer revisable')
            budgets = WorkflowBudgets(**{f'{role}_{direction}': getattr(source, f'{role}_{direction}_tokens')
                for role in ('planner', 'writer', 'summarizer', 'reviewer')
                for direction in ('input', 'output')})
            from ainovel.models import StageRoadmapVersion, StageWorkflowNode
            from ainovel.services.stage_planning import PLOT_FORMAT
            mapping = self.session.get(StageWorkflow, source.id)
            roadmap = self.session.get(StageRoadmapVersion, mapping.roadmap_id) if mapping else None
            from ainovel.services.writing_maintenance import maintenance_enabled
            child = workflows._start_in_transaction(row.project_id, source.provider_name,
                source.model_name, source.requested_chapters, budgets,
                generation_version=source.generation_version,
                  automatic_maintenance=maintenance_enabled(self.session, source.id),
                model_profile_version_id=source.model_profile_version_id,
                _planning_format=PLOT_FORMAT if roadmap and roadmap.payload.get('format') == PLOT_FORMAT else None)
            from ainovel.models import WorkflowPromptSnapshot, PromptVersion
            from ainovel.agents.revision_prompts import revision_prompt
            from ainovel.services.prompts import PromptService
            for snapshot in self.session.scalars(select(WorkflowPromptSnapshot).where(
                    WorkflowPromptSnapshot.workflow_id == child.id)):
                body = snapshot.prompt_body + revision_prompt(snapshot.role, child.generation_version)
                version = self.session.scalar(select(PromptVersion).where(
                    PromptVersion.role == snapshot.role,
                    PromptVersion.content_hash == hashlib.sha256(body.encode('utf-8')).hexdigest()))
                if version is None:
                    version = PromptService(self.session)._create_version_uncommitted(snapshot.role, body, 'author_revision')
                snapshot.prompt_body, snapshot.prompt_version_id = body, version.id
            self.session.flush()
            if mapping:
                self.session.add(StageWorkflow(workflow_id=child.id, stage_id=mapping.stage_id,
                    roadmap_id=mapping.roadmap_id, confirmed_start=mapping.confirmed_start))
                self.session.flush()
                for node in self.session.scalars(select(StageWorkflowNode).where(StageWorkflowNode.workflow_id == source.id)):
                    self.session.add(StageWorkflowNode(workflow_id=child.id, ordinal=node.ordinal,
                        node_id=node.node_id, stage_ordinal=node.stage_ordinal, book_ordinal=node.book_ordinal))
            policy = self.session.scalar(select(WorkflowContextPolicy).where(
                WorkflowContextPolicy.workflow_id == source.id, WorkflowContextPolicy.active.is_(True)))
            if policy:
                self.session.add(WorkflowContextPolicy(id=str(uuid4()), workflow_id=child.id,
                    version_number=1, strategy=policy.strategy, card_id=policy.card_id,
                    source_versions=deepcopy(policy.source_versions), previous_policy_id=policy.id,
                    preview_fingerprint=policy.preview_fingerprint, active=True))
            row.child_workflow_id, row.status = child.id, 'PREPARED'
            self.session.flush()
            if row.kind == 'content' and not row.changes_plan:
                from ainovel.services.revision_inheritance import inherit_approved_plan
                inherit_approved_plan(self.session, row, child)
            self.session.commit()
            return child
        except Exception:
            self.session.rollback()
            raise

    def claim_run(self, revision_id, request_token, expected_workflow_revision):
        """A durable local submission receipt; never a claim of provider exactly-once."""
        if not request_token or len(request_token) > 64:
            raise ValueError('request token required')
        try:
            self.session.expire_all()
            prior = self.session.scalar(select(AuthorRevisionRun).where(AuthorRevisionRun.request_token == request_token))
            if prior:
                if prior.revision_id != revision_id:
                    raise ValueError('request token belongs to another revision')
                return False
            row = self.get(revision_id)
            workflow = self.session.get(GenerationWorkflow, row.child_workflow_id) if row.child_workflow_id else None
            from ainovel.services.workflows import EXECUTABLE_WORKFLOW_STATUSES
            if (not workflow or row.status not in {'PREPARED', 'PAUSED'}
                    or workflow.revision != expected_workflow_revision
                    or workflow.status not in EXECUTABLE_WORKFLOW_STATUSES):
                raise ValueError('revision run conflict')
            if self.session.scalar(select(AuthorRevisionRun.id).where(
                    AuthorRevisionRun.revision_id == row.id,
                    AuthorRevisionRun.status.in_(['CLAIMED', 'UNCERTAIN']))):
                raise ValueError('previous revision run remains unresolved')
            claimed = self.session.execute(update(AuthorRevision).where(
                AuthorRevision.id == row.id, AuthorRevision.status == row.status,
                AuthorRevision.revision == row.revision).values(status='RUNNING', revision=row.revision+1))
            if claimed.rowcount != 1:
                raise ValueError('revision run conflict')
            self.session.add(AuthorRevisionRun(id=str(uuid4()), revision_id=row.id,
                request_token=request_token, expected_workflow_revision=expected_workflow_revision,
                status='CLAIMED', started_at=datetime.now(timezone.utc)))
            self.session.commit()
            return True
        except Exception:
            self.session.rollback()
            raise

    def sync(self, revision_id):
        row = self.get(revision_id)
        if not row.child_workflow_id:
            return row
        workflow = self.session.get(GenerationWorkflow, row.child_workflow_id)
        status = workflow.status
        target = row.status
        if row.kind == 'plan' or row.changes_plan:
            if self.session.scalar(select(PlanDecision.id).where(
                    PlanDecision.workflow_id == workflow.id, PlanDecision.decision == 'approved')):
                target = 'APPROVED'
        if target != 'APPROVED':
            if status in {'AWAITING_PLAN_APPROVAL', 'AWAITING_CONTENT_APPROVAL'}:
                target = 'AWAITING_REVIEW'
            elif status == 'COMPLETED':
                target = 'APPROVED'
            elif status in {'REJECTED', 'CANCELLED'}:
                target = status
            elif status.startswith('PAUSED') or status == 'FAILED':
                target = 'PAUSED'
        if row.status != target:
            row.status, row.revision = target, row.revision+1
            self.session.commit()
        return row

    def finish_run(self, revision_id, request_token, *, uncertain=False):
        run = self.session.scalar(select(AuthorRevisionRun).where(
            AuthorRevisionRun.revision_id == revision_id, AuthorRevisionRun.request_token == request_token))
        if run and run.status == 'CLAIMED':
            run.status = 'UNCERTAIN' if uncertain else 'FINISHED'
            run.finished_at = datetime.now(timezone.utc)
            row = self.get(revision_id)
            row.status, row.revision = 'PAUSED', row.revision+1
            self.session.commit()
        return self.sync(revision_id)

    def chain_usage(self, revision_id):
        from ainovel.models import ModelAttempt
        ids, seen = set(), set()
        row = self.get(revision_id)
        while row and row.id not in seen:
            seen.add(row.id)
            ids.add(row.source_workflow_id)
            if row.child_workflow_id:
                ids.add(row.child_workflow_id)
            row = self.session.get(AuthorRevision, row.parent_id) if row.parent_id else None
        attempts = self.session.scalars(select(ModelAttempt).join(WorkflowStep,
            ModelAttempt.step_id == WorkflowStep.id).where(WorkflowStep.workflow_id.in_(ids))).all()
        return dict(known_input=sum(a.input_tokens or 0 for a in attempts),
            known_output=sum(a.output_tokens or 0 for a in attempts), model_calls=len(attempts),
            usage_complete=all(a.input_tokens is not None and a.output_tokens is not None for a in attempts))

    def reconcile_run(self, revision_id, actor, *, confirmed=False):
        from ainovel.models import ProjectLLMClaim
        from ainovel.services.project_llm_guard import PROCESS_STARTED
        if not confirmed or not actor.strip():
            raise ValueError('explicit usage and stopped-worker confirmation required')
        try:
            row = self.get(revision_id)
            self.session.execute(update(NovelProject).where(NovelProject.id == row.project_id)
                .values(title=NovelProject.title))
            self.session.expire_all()
            row = self.get(revision_id)
            if self.session.get(ProjectLLMClaim, row.project_id):
                raise ValueError('model or workflow claim remains active; reconcile it first')
            receipts = self.session.scalars(select(AuthorRevisionRun).where(
                AuthorRevisionRun.revision_id == row.id, AuthorRevisionRun.status.in_(['CLAIMED','UNCERTAIN']))).all()
            if any(r.status == 'CLAIMED' and r.started_at >= PROCESS_STARTED for r in receipts):
                raise ValueError('current-process submission may still be running')
            now = datetime.now(timezone.utc)
            running = self.session.scalars(select(WorkflowStep).where(
                WorkflowStep.workflow_id == row.child_workflow_id, WorkflowStep.status == 'RUNNING')).all()
            if any(s.lease_expires_at is None or s.lease_expires_at > now for s in running):
                raise ValueError('workflow lease remains active')
            if running and receipts:
                from ainovel.services.workflows import WorkflowService
                # This local recovery commits first. A crash afterward still leaves the
                # durable run receipt blocking dispatch until another explicit acknowledgement.
                WorkflowService(self.session).recover_expired_claims(row.child_workflow_id, now)
            for receipt in receipts:
                receipt.status, receipt.finished_at = 'FINISHED', datetime.now(timezone.utc)
            if receipts:
                row.status, row.revision = 'PAUSED', row.revision+1
                self.session.add(AuditEvent(id=str(uuid4()), project_id=row.project_id, entity_type='author_revision',
                    entity_id=row.id, action='revision_run_reconciled', actor=actor,
                    details={'receipt_ids': [r.id for r in receipts], 'usage_remains_unknown': True}))
            self.session.commit()
        except Exception:
            self.session.rollback()
            raise
