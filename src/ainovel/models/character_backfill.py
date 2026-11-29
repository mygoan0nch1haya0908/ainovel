from sqlalchemy import ForeignKey, Integer, JSON, String, Index, UniqueConstraint, CheckConstraint, text
from sqlalchemy.orm import Mapped, mapped_column
from ainovel.models.base import Base, TimestampMixin


class CharacterBackfillJob(TimestampMixin, Base):
    __tablename__ = 'character_backfill_jobs'
    __table_args__ = (
        CheckConstraint("status IN ('ACTIVE','COMPLETED','FAILED')"),
        Index('uq_character_backfill_active', 'workflow_id', unique=True,
              sqlite_where=text("status = 'ACTIVE'"), postgresql_where=text("status = 'ACTIVE'")),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workflow_id: Mapped[str] = mapped_column(ForeignKey('generation_workflows.id'))
    status: Mapped[str] = mapped_column(String(16), default='ACTIVE')
    revision: Mapped[int] = mapped_column(Integer, default=1)
    actor: Mapped[str] = mapped_column(String(255))
    bindings: Mapped[dict] = mapped_column(JSON)


class CharacterBackfillItem(Base):
    __tablename__ = 'character_backfill_items'
    __table_args__ = (UniqueConstraint('job_id', 'ordinal'),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    job_id: Mapped[str] = mapped_column(ForeignKey('character_backfill_jobs.id'), index=True)
    ordinal: Mapped[int] = mapped_column(Integer)
    body_id: Mapped[str] = mapped_column(ForeignKey('workflow_artifacts.id'))
    body_hash: Mapped[str] = mapped_column(String(64))
    step_id: Mapped[str] = mapped_column(ForeignKey('workflow_steps.id'), unique=True)
    result_artifact_id: Mapped[str | None] = mapped_column(ForeignKey('workflow_artifacts.id'), nullable=True)
