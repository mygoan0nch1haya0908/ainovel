"""Track incremental author approvals without rewriting original workflow plans."""
from alembic import op
import sqlalchemy as sa

revision = '0014_partial_approval'
down_revision = '0013_author_revisions'
branch_labels = depends_on = None


def upgrade():
    # Naming convention makes SQLite's originally unnamed unique addressable.
    convention = {'uq': 'uq_%(table_name)s_%(column_0_name)s'}
    with op.batch_alter_table('writing_batches', naming_convention=convention) as batch:
        batch.drop_constraint('uq_writing_batches_source_workflow_id', type_='unique')
    op.create_index('ix_writing_batches_source_workflow_id','writing_batches',['source_workflow_id'])
    op.create_table('workflow_approval_segments',
        sa.Column('id',sa.String(36),primary_key=True),
        sa.Column('workflow_id',sa.String(36),sa.ForeignKey('generation_workflows.id'),nullable=False),
        sa.Column('start_ordinal',sa.Integer,nullable=False),
        sa.Column('end_ordinal',sa.Integer,nullable=False),
        sa.Column('batch_id',sa.String(36),sa.ForeignKey('writing_batches.id'),unique=True),
        sa.Column('status',sa.String(32),nullable=False),
        sa.Column('revision',sa.Integer,nullable=False),
        sa.Column('plan_hash',sa.String(64),nullable=False),
        sa.Column('artifact_manifest',sa.JSON,nullable=False),
        sa.Column('review_artifact_id',sa.String(36),sa.ForeignKey('workflow_artifacts.id')),
        sa.Column('resume_position',sa.Integer,nullable=False),
        sa.Column('created_at',sa.DateTime(timezone=True),nullable=False),
        sa.Column('updated_at',sa.DateTime(timezone=True),nullable=False),
        sa.CheckConstraint('start_ordinal >= 1 AND end_ordinal >= start_ordinal AND end_ordinal <= 5', name='ck_segment_range'))
    op.create_index('ix_workflow_approval_segments_workflow_id','workflow_approval_segments',['workflow_id'])
    op.create_table('approved_workflow_chapters',
        sa.Column('workflow_id',sa.String(36),sa.ForeignKey('generation_workflows.id'),primary_key=True),
        sa.Column('original_ordinal',sa.Integer,primary_key=True),
        sa.Column('chapter_id',sa.String(36),sa.ForeignKey('chapters.id'),nullable=False,unique=True),
        sa.Column('segment_id',sa.String(36),sa.ForeignKey('workflow_approval_segments.id')),
        sa.Column('created_at',sa.DateTime(timezone=True),nullable=False),
        sa.Column('updated_at',sa.DateTime(timezone=True),nullable=False))
    op.execute(sa.text('''INSERT INTO approved_workflow_chapters
        (workflow_id, original_ordinal, chapter_id, created_at, updated_at)
        SELECT b.source_workflow_id, c.ordinal, c.id, c.created_at, c.updated_at
        FROM chapters c JOIN writing_batches b ON b.id=c.batch_id
        JOIN generation_workflows w ON w.id=b.source_workflow_id
        WHERE b.status='approved' AND c.official_chapter_number IS NOT NULL'''))


def downgrade():
    bind=op.get_bind()
    if bind.execute(sa.text('SELECT COUNT(*) FROM workflow_approval_segments')).scalar():
        raise ValueError('Cannot discard partial approval evidence; restore a backup.')
    if bind.execute(sa.text('SELECT source_workflow_id FROM writing_batches WHERE source_workflow_id IS NOT NULL GROUP BY source_workflow_id HAVING COUNT(*)>1')).first():
        raise ValueError('Cannot discard multiple batches; restore a backup.')
    op.drop_table('approved_workflow_chapters')
    op.drop_index('ix_workflow_approval_segments_workflow_id',table_name='workflow_approval_segments')
    op.drop_table('workflow_approval_segments')
    op.drop_index('ix_writing_batches_source_workflow_id',table_name='writing_batches')
    with op.batch_alter_table('writing_batches') as batch:
        batch.create_unique_constraint('uq_writing_batches_source_workflow_id',['source_workflow_id'])
