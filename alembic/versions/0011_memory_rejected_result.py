"""Keep rejected structured extraction output separate from usable chunks."""
from alembic import op
import sqlalchemy as sa

revision = '0011_memory_rejected_result'
down_revision = '0010_memory_extraction'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('memory_extraction_attempts', sa.Column('rejected_result', sa.JSON(none_as_null=True), nullable=True))


def downgrade():
    if op.get_bind().execute(sa.text('SELECT COUNT(*) FROM memory_extraction_attempts WHERE rejected_result IS NOT NULL')).scalar():
        raise ValueError('Cannot discard rejected extraction evidence; restore a backup.')
    with op.batch_alter_table('memory_extraction_attempts') as batch:
        batch.drop_column('rejected_result')
