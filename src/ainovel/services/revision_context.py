"""Required, untrimmed author feedback inserted before request budgeting."""
from copy import deepcopy
from sqlalchemy import select
from ainovel.models import AuthorRevision


def build_revision_input(session, workflow_id, role, ordinal=None):
    revision = session.scalar(select(AuthorRevision).where(AuthorRevision.child_workflow_id == workflow_id))
    if revision is None:
        return None
    from ainovel.services.author_revisions import AuthorRevisionService, fingerprint
    from ainovel.services.scoped_context import MemoryContextBlocked
    try:
        current = AuthorRevisionService(session).source_view(revision.project_id,
            revision.source_workflow_id, revision.source_batch_id)
        if (current.baseline != revision.source_snapshot['baseline']
                or fingerprint(current.plan) != fingerprint(revision.source_snapshot['plan'])
                or fingerprint(current.chapters) != fingerprint(revision.source_snapshot['chapters'])):
            raise ValueError('changed revision baseline')
        from ainovel.models import WorkflowContextPolicy
        policies = [session.scalar(select(WorkflowContextPolicy).where(
            WorkflowContextPolicy.workflow_id == wid, WorkflowContextPolicy.active.is_(True)))
            for wid in (revision.source_workflow_id, workflow_id)]
        def policy_values(policy):
            return (policy.strategy, policy.card_id, policy.source_versions) if policy else None
        if policy_values(policies[0]) != policy_values(policies[1]):
            raise ValueError('revision memory policy changed')
    except ValueError:
        raise MemoryContextBlocked(['revision_source_stale / 修订来源或基线已变化，请重新核对']) from None
    if role == 'chapter_writer' and revision.kind == 'content' and not revision.changes_plan:
        source = next(c for c in revision.source_snapshot['chapters'] if c['ordinal'] == ordinal)
        neighbors = [dict(ordinal=c['ordinal'], body=c['body']) for c in revision.source_snapshot['chapters']
                     if c['ordinal'] == ordinal + 1 and c['ordinal'] not in revision.chapter_ordinals]
        return dict(kind='content', feedback=revision.feedback, source_chapter=deepcopy(source),
                    readonly_next_chapters=neighbors, selected_ordinals=revision.chapter_ordinals)
    if role != 'batch_planner':
        return None
    return dict(kind=revision.kind, feedback=revision.feedback,
                source_plan=deepcopy(revision.source_snapshot['plan']),
                selected_ordinals=list(revision.chapter_ordinals),
                changes_plan=revision.changes_plan)
