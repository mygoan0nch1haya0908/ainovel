"""Explicit memory scope and local repair evidence."""
from alembic import op
import sqlalchemy as sa
import json

revision = '0012_memory_scope_repair'
down_revision = '0011_memory_rejected_result'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('story_memory_entries', sa.Column('scope', sa.String(16), nullable=False, server_default='local'))
    op.execute("UPDATE story_memory_entries SET scope='global' WHERE kind='rule'")
    with op.batch_alter_table('story_memory_entries') as batch:
        batch.alter_column('scope', server_default=None)
    op.create_table('memory_extraction_repairs',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('job_id', sa.String(36), sa.ForeignKey('memory_extraction_jobs.id'), nullable=False),
        sa.Column('chunk_id', sa.String(36), sa.ForeignKey('memory_extraction_chunks.id'), nullable=False),
        sa.Column('attempt_id', sa.String(36), sa.ForeignKey('memory_extraction_attempts.id'), nullable=False, unique=True),
        sa.Column('result', sa.JSON(), nullable=False),
        sa.Column('original_fingerprint', sa.String(64), nullable=False),
        sa.Column('result_fingerprint', sa.String(64), nullable=False),
        sa.Column('source_fingerprint', sa.String(64), nullable=False),
        sa.Column('chunk_fingerprint', sa.String(64), nullable=False),
        sa.Column('actor', sa.String(255), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False))


def downgrade():
    bind = op.get_bind()
    if bind.execute(sa.text('SELECT COUNT(*) FROM memory_extraction_repairs')).scalar():
        raise ValueError('Cannot discard repair evidence; restore a backup.')
    if bind.execute(sa.text("SELECT COUNT(*) FROM story_memory_entries WHERE scope='global' AND kind!='rule'")).scalar():
        raise ValueError('Cannot discard global facts; restore a backup.')
    # Old contracts forbid unknown keys. Even a rule's explicit scope makes
    # persisted JSON incompatible; never strip it and invalidate evidence hashes.
    def has_scope(value):
        if isinstance(value, dict):
            return 'scope' in value or any(has_scope(v) for v in value.values())
        return isinstance(value, list) and any(has_scope(v) for v in value)
    for table, column in (('memory_card_versions', 'entries'), ('memory_extraction_jobs', 'snapshot'),
                          ('memory_extraction_chunks', 'snapshot'), ('memory_extraction_chunks', 'result'),
                          ('memory_extraction_attempts', 'rejected_result')):
        for (encoded,) in bind.execute(sa.text(f'SELECT {column} FROM {table} WHERE {column} IS NOT NULL')):
            if has_scope(json.loads(encoded)):
                raise ValueError('Cannot downgrade scope-bearing JSON; restore a backup.')
    with op.batch_alter_table('story_memory_entries') as batch:
        batch.drop_column('scope')
    op.drop_table('memory_extraction_repairs')
