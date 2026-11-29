from sqlalchemy import Boolean, ForeignKey, Integer, JSON, String, UniqueConstraint, CheckConstraint
from sqlalchemy.orm import Mapped, mapped_column
from ainovel.models.base import Base, TimestampMixin


class CorrectionCycle(TimestampMixin, Base):
    __tablename__='correction_cycles'
    __table_args__=(UniqueConstraint('workflow_id','review_step_id','review_revision'),
        CheckConstraint("status IN ('PROPOSE','APPLY','RECHECK','AUTHOR','DONE')"),)
    id: Mapped[str]=mapped_column(String(36),primary_key=True)
    workflow_id: Mapped[str]=mapped_column(ForeignKey('generation_workflows.id'),index=True)
    review_step_id: Mapped[str]=mapped_column(ForeignKey('workflow_steps.id'))
    review_revision: Mapped[int]=mapped_column(Integer)
    revision: Mapped[int]=mapped_column(Integer,default=1)
    status: Mapped[str]=mapped_column(String(16),default='PROPOSE')
    proposal_reserved: Mapped[bool]=mapped_column(Boolean,default=False)
    recheck_reserved: Mapped[bool]=mapped_column(Boolean,default=False)
    applied: Mapped[bool]=mapped_column(Boolean,default=False)
    bindings: Mapped[dict]=mapped_column(JSON)
    proposal: Mapped[dict | None]=mapped_column(JSON,nullable=True)
    reasons: Mapped[list]=mapped_column(JSON,default=list)
    proposal_attempt_id: Mapped[str | None]=mapped_column(ForeignKey('model_attempts.id'))
    recheck_attempt_id: Mapped[str | None]=mapped_column(ForeignKey('model_attempts.id'))
