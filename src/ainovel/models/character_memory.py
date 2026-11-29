from sqlalchemy import ForeignKey, Integer, JSON, String, Text, UniqueConstraint, CheckConstraint
from sqlalchemy.orm import Mapped, mapped_column
from ainovel.models.base import Base, TimestampMixin


class CharacterEntity(TimestampMixin, Base):
    __tablename__='character_entities'
    id: Mapped[str]=mapped_column(String(36),primary_key=True)
    project_id: Mapped[str]=mapped_column(ForeignKey('novel_projects.id'),index=True)
    name: Mapped[str]=mapped_column(String(255))
    revision: Mapped[int]=mapped_column(Integer,default=1)


class CharacterObservationRecord(TimestampMixin, Base):
    __tablename__='character_observations'
    __table_args__=(UniqueConstraint('workflow_id','body_hash','observation_key'),
        CheckConstraint("status IN ('CANDIDATE','PENDING','OFFICIAL','INVALIDATED','REJECTED')"),)
    id: Mapped[str]=mapped_column(String(36),primary_key=True)
    project_id: Mapped[str]=mapped_column(ForeignKey('novel_projects.id'),index=True)
    workflow_id: Mapped[str]=mapped_column(ForeignKey('generation_workflows.id'),index=True)
    body_id: Mapped[str]=mapped_column(ForeignKey('workflow_artifacts.id'))
    summary_id: Mapped[str]=mapped_column(ForeignKey('workflow_artifacts.id'))
    body_hash: Mapped[str]=mapped_column(String(64))
    observation_key: Mapped[str]=mapped_column(String(255))
    ordinal: Mapped[int]=mapped_column(Integer)
    name: Mapped[str]=mapped_column(String(255))
    identity: Mapped[str]=mapped_column(Text)
    evidence: Mapped[list]=mapped_column(JSON)
    point_ids: Mapped[list]=mapped_column(JSON,default=list)
    status: Mapped[str]=mapped_column(String(16),default='CANDIDATE')
    revision: Mapped[int]=mapped_column(Integer,default=1)
    entity_id: Mapped[str | None]=mapped_column(ForeignKey('character_entities.id'))
    chapter_id: Mapped[str | None]=mapped_column(ForeignKey('chapters.id'))
    supersedes_id: Mapped[str | None]=mapped_column(ForeignKey('character_observations.id'))
