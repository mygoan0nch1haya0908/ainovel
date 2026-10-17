from datetime import datetime
from sqlalchemy import ForeignKey, Integer, JSON, String, Text, event, inspect
from sqlalchemy.orm import Mapped, mapped_column
from ainovel.models.base import Base, TimestampMixin
from ainovel.models.workflow import UTCDateTime


class AuthorRevision(TimestampMixin, Base):
    __tablename__ = 'author_revisions'
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey('novel_projects.id'), index=True)
    source_workflow_id: Mapped[str] = mapped_column(ForeignKey('generation_workflows.id'))
    source_batch_id: Mapped[str | None] = mapped_column(ForeignKey('writing_batches.id'))
    parent_id: Mapped[str | None] = mapped_column(ForeignKey('author_revisions.id'))
    child_workflow_id: Mapped[str | None] = mapped_column(ForeignKey('generation_workflows.id'), unique=True)
    kind: Mapped[str] = mapped_column(String(16))
    feedback: Mapped[str] = mapped_column(Text)
    chapter_ordinals: Mapped[list] = mapped_column(JSON)
    changes_plan: Mapped[bool] = mapped_column(default=False)
    source_snapshot: Mapped[dict] = mapped_column(JSON)
    source_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32))
    revision: Mapped[int] = mapped_column(Integer, default=1)
    submission_token: Mapped[str | None] = mapped_column(String(64), unique=True)
    actor: Mapped[str] = mapped_column(String(255))


class AuthorRevisionRun(Base):
    __tablename__ = 'author_revision_runs'
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    revision_id: Mapped[str] = mapped_column(ForeignKey('author_revisions.id'))
    request_token: Mapped[str] = mapped_column(String(64), unique=True)
    expected_workflow_revision: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16))
    started_at: Mapped[datetime] = mapped_column(UTCDateTime())
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


@event.listens_for(AuthorRevision, 'before_update')
def protect_frozen_revision(mapper, connection, target):
    state = inspect(target)
    old = state.attrs.status.history.deleted
    frozen = (old[0] if old else target.status) != 'DRAFT'
    if frozen and any(state.attrs[name].history.has_changes() for name in (
        'project_id', 'source_workflow_id', 'source_batch_id', 'parent_id', 'kind',
        'feedback', 'chapter_ordinals', 'changes_plan', 'source_snapshot', 'source_hash', 'actor'
    )):
        raise ValueError('revision inputs are frozen')
