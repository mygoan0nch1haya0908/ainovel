from difflib import unified_diff
import json
from sqlalchemy import select
from ainovel.models import WorkflowArtifact, WorkflowStep, Chapter, GenerationWorkflow
from ainovel.services.author_revisions import AuthorRevisionService


def revision_diff(session, revision_id):
    row = AuthorRevisionService(session).get(revision_id)
    child = session.get(GenerationWorkflow, row.child_workflow_id) if row.child_workflow_id else None
    results = []
    if row.kind == 'plan' or row.changes_plan:
        old = json.dumps(row.source_snapshot['plan'], ensure_ascii=False, indent=2).splitlines()
        artifact = session.scalar(select(WorkflowArtifact).join(WorkflowStep,
            WorkflowStep.active_artifact_id == WorkflowArtifact.id).where(
            WorkflowArtifact.workflow_id == row.child_workflow_id, WorkflowArtifact.kind == 'batch_plan')) if child else None
        new = json.dumps(artifact.payload, ensure_ascii=False, indent=2).splitlines() if artifact else None
        results.append(dict(title='本批计划', before='\n'.join(old), after='\n'.join(new) if new else None,
            diff='\n'.join(unified_diff(old, new, fromfile='原计划', tofile='修订计划', lineterm='')) if new else '', reused=False))
    else:
        chapters = session.scalars(select(Chapter).where(Chapter.batch_id == child.candidate_batch_id)).all() if child and child.candidate_batch_id else []
        bodies = {c.ordinal: c.body for c in chapters}
        if child and not child.candidate_batch_id:
            artifacts = session.scalars(select(WorkflowArtifact).join(WorkflowStep,
                WorkflowStep.active_artifact_id == WorkflowArtifact.id).where(
                WorkflowArtifact.workflow_id == child.id, WorkflowArtifact.kind == 'chapter_draft',
                WorkflowStep.status == 'COMPLETED')).all()
            bodies = {a.ordinal: a.payload['body'] for a in artifacts}
        for old in row.source_snapshot['chapters']:
            new = bodies.get(old['ordinal'])
            results.append(dict(title=f"第 {old['ordinal']} 章 · {old['title']}", before=old['body'],
                after=new, reused=old['ordinal'] not in row.chapter_ordinals,
                diff='\n'.join(unified_diff(old['body'].splitlines(), new.splitlines(),
                    fromfile='原文', tofile='修订正文', lineterm='')) if new else ''))
    return dict(items=results)
