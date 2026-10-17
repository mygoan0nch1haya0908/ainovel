"""Preserve author feedback revisions and dispatch receipts."""
from alembic import op
import sqlalchemy as sa

revision = '0013_author_revisions'
down_revision = '0012_memory_scope_repair'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('author_revisions',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('project_id', sa.String(36), sa.ForeignKey('novel_projects.id'), nullable=False),
        sa.Column('source_workflow_id', sa.String(36), sa.ForeignKey('generation_workflows.id'), nullable=False),
        sa.Column('source_batch_id', sa.String(36), sa.ForeignKey('writing_batches.id')),
        sa.Column('parent_id', sa.String(36), sa.ForeignKey('author_revisions.id')),
        sa.Column('child_workflow_id', sa.String(36), sa.ForeignKey('generation_workflows.id'), unique=True),
        sa.Column('kind', sa.String(16), nullable=False),
        sa.Column('feedback', sa.Text, nullable=False),
        sa.Column('chapter_ordinals', sa.JSON, nullable=False),
        sa.Column('changes_plan', sa.Boolean, nullable=False),
        sa.Column('source_snapshot', sa.JSON, nullable=False),
        sa.Column('source_hash', sa.String(64), nullable=False),
        sa.Column('status', sa.String(32), nullable=False),
        sa.Column('revision', sa.Integer, nullable=False),
        sa.Column('submission_token', sa.String(64), unique=True),
        sa.Column('actor', sa.String(255), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False))
    op.create_index('ix_author_revisions_project_id', 'author_revisions', ['project_id'])
    op.create_table('author_revision_runs',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('revision_id', sa.String(36), sa.ForeignKey('author_revisions.id'), nullable=False),
        sa.Column('request_token', sa.String(64), nullable=False, unique=True),
        sa.Column('expected_workflow_revision', sa.Integer, nullable=False),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('finished_at', sa.DateTime(timezone=True)))


def downgrade():
    bind = op.get_bind()
    if bind.execute(sa.text('SELECT COUNT(*) FROM author_revisions')).scalar():
        raise ValueError('Cannot discard revision evidence; restore a backup.')
    op.drop_table('author_revision_runs')
    op.drop_index('ix_author_revisions_project_id', table_name='author_revisions')
    op.drop_table('author_revisions')
