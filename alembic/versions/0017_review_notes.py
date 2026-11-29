"""Review opinions have a lifecycle independent of generated prose."""
from alembic import op
import sqlalchemy as sa

revision = '0017_review_notes'
down_revision = '0016_character_backfill'
branch_labels = depends_on = None


def upgrade():
    op.create_table('review_notes',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('project_id', sa.String(36), sa.ForeignKey('novel_projects.id'), nullable=False),
        sa.Column('source_key', sa.String(255), nullable=False),
        sa.Column('body', sa.Text(), nullable=False),
        sa.Column('start_chapter', sa.Integer()), sa.Column('end_chapter', sa.Integer()),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('deleted', sa.Boolean(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint('project_id', 'source_key'))
    op.create_index('ix_review_notes_project_id', 'review_notes', ['project_id'])


def downgrade():
    if op.get_bind().execute(sa.text('select count(*) from review_notes')).scalar():
        raise ValueError('Review opinions must be exported before downgrade')
    op.drop_table('review_notes')
