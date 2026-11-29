from sqlalchemy import ForeignKey, Integer, JSON, String, UniqueConstraint, CheckConstraint
from sqlalchemy.orm import Mapped, mapped_column
from ainovel.models.base import Base, TimestampMixin


class WorkflowApprovalSegment(TimestampMixin, Base):
    __tablename__ = 'workflow_approval_segments'
    __table_args__ = (CheckConstraint('start_ordinal >= 1 AND end_ordinal >= start_ordinal AND end_ordinal <= 5', name='ck_segment_range'),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workflow_id: Mapped[str] = mapped_column(ForeignKey('generation_workflows.id'), index=True)
    start_ordinal: Mapped[int] = mapped_column(Integer)
    end_ordinal: Mapped[int] = mapped_column(Integer)
    batch_id: Mapped[str | None] = mapped_column(ForeignKey('writing_batches.id'), unique=True)
    status: Mapped[str] = mapped_column(String(32))
    revision: Mapped[int] = mapped_column(Integer, default=1)
    plan_hash: Mapped[str] = mapped_column(String(64))
    artifact_manifest: Mapped[dict] = mapped_column(JSON)
    review_artifact_id: Mapped[str | None] = mapped_column(ForeignKey('workflow_artifacts.id'))
    resume_position: Mapped[int] = mapped_column(Integer)


class ApprovedWorkflowChapter(TimestampMixin, Base):
    __tablename__ = 'approved_workflow_chapters'
    workflow_id: Mapped[str] = mapped_column(ForeignKey('generation_workflows.id'), primary_key=True)
    original_ordinal: Mapped[int] = mapped_column(Integer, primary_key=True)
    chapter_id: Mapped[str] = mapped_column(ForeignKey('chapters.id'), unique=True)
    segment_id: Mapped[str | None] = mapped_column(ForeignKey('workflow_approval_segments.id'))
