from sqlalchemy import Boolean, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from ainovel.models.base import Base, TimestampMixin


class ReviewNote(TimestampMixin, Base):
    __tablename__ = 'review_notes'
    __table_args__ = (UniqueConstraint('project_id', 'source_key'),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey('novel_projects.id'), index=True)
    source_key: Mapped[str] = mapped_column(String(255))
    body: Mapped[str] = mapped_column(Text)
    start_chapter: Mapped[int | None] = mapped_column(Integer)
    end_chapter: Mapped[int | None] = mapped_column(Integer)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
