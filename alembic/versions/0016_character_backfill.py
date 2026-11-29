"""Independent bounded legacy character extraction jobs."""
from alembic import op
import sqlalchemy as sa

revision = '0016_character_backfill'
down_revision = '0015_auto_correction'
branch_labels = depends_on = None


def upgrade():
    op.create_table('character_backfill_jobs',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('workflow_id', sa.String(36), sa.ForeignKey('generation_workflows.id'), nullable=False),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('revision', sa.Integer, nullable=False),
        sa.Column('actor', sa.String(255), nullable=False),
        sa.Column('bindings', sa.JSON, nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("status IN ('ACTIVE','COMPLETED','FAILED')"))
    op.create_index('uq_character_backfill_active', 'character_backfill_jobs', ['workflow_id'], unique=True,
        sqlite_where=sa.text("status = 'ACTIVE'"), postgresql_where=sa.text("status = 'ACTIVE'"))
    op.create_table('character_backfill_items',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('job_id', sa.String(36), sa.ForeignKey('character_backfill_jobs.id'), nullable=False),
        sa.Column('ordinal', sa.Integer, nullable=False),
        sa.Column('body_id', sa.String(36), sa.ForeignKey('workflow_artifacts.id'), nullable=False),
        sa.Column('body_hash', sa.String(64), nullable=False),
        sa.Column('step_id', sa.String(36), sa.ForeignKey('workflow_steps.id'), nullable=False, unique=True),
        sa.Column('result_artifact_id', sa.String(36), sa.ForeignKey('workflow_artifacts.id')),
        sa.UniqueConstraint('job_id', 'ordinal'))
    op.create_index('ix_character_backfill_items_job_id', 'character_backfill_items', ['job_id'])


def downgrade():
    for table in ('character_backfill_jobs', 'character_backfill_items'):
        if op.get_bind().execute(sa.text('SELECT count(*) FROM ' + table)).scalar():
            raise ValueError('Cannot discard character extraction evidence; restore a backup.')
    op.drop_table('character_backfill_items')
    op.drop_table('character_backfill_jobs')
