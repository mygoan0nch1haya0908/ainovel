"""Read the canonical approved chapters without materializing draft history."""
from sqlalchemy import func, select

from ainovel.models import Chapter, WritingBatch

PAGE_SIZE = 50


class ApprovedReadingService:
    def __init__(self, session):
        self.session = session

    def _query(self, project_id, *columns):
        return select(*columns).join(WritingBatch, WritingBatch.id == Chapter.batch_id).where(
            Chapter.project_id == project_id,
            WritingBatch.project_id == project_id,
            WritingBatch.status == 'approved',
            Chapter.status.in_(('official', 'published')),
            Chapter.official_chapter_number > 0,
        )

    def catalog(self, project_id: str, page: int = 1):
        if type(page) is not int or page < 1:
            raise ValueError('invalid page')
        total = self.session.scalar(self._query(project_id, func.count(Chapter.id)))
        if page > max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE):
            raise LookupError('page not found')
        rows = self.session.execute(self._query(project_id,
            Chapter.official_chapter_number, Chapter.title, Chapter.visible_char_count,
            Chapter.status, Chapter.revision, Chapter.updated_at,
        ).order_by(Chapter.official_chapter_number).limit(PAGE_SIZE).offset((page - 1) * PAGE_SIZE)).mappings().all()
        return {'chapters': rows, 'total': total, 'page': page,
                'has_next': page * PAGE_SIZE < total}

    def chapter(self, project_id: str, number: int):
        if type(number) is not int or number < 1:
            raise ValueError('invalid chapter number')
        chapter = self.session.execute(self._query(project_id,
            Chapter.official_chapter_number, Chapter.title, Chapter.body,
            Chapter.visible_char_count, Chapter.status, Chapter.revision, Chapter.updated_at,
        ).where(Chapter.official_chapter_number == number)).mappings().one_or_none()
        if chapter is None:
            raise LookupError('approved chapter not found')
        previous = self.session.scalar(self._query(project_id, func.max(Chapter.official_chapter_number))
            .where(Chapter.official_chapter_number < number))
        following = self.session.scalar(self._query(project_id, func.min(Chapter.official_chapter_number))
            .where(Chapter.official_chapter_number > number))
        preceding = self.session.scalar(self._query(project_id, func.count(Chapter.id))
            .where(Chapter.official_chapter_number < number))
        return {'chapter': chapter, 'previous': previous, 'following': following,
                'catalog_page': preceding // PAGE_SIZE + 1}
