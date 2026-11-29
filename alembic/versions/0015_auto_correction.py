"""Add durable correction cycles and provenance-bound character observations."""
from alembic import op
import sqlalchemy as sa

revision='0015_auto_correction'
down_revision='0014_partial_approval'
branch_labels=depends_on=None


def timestamps():
    return [sa.Column('created_at',sa.DateTime(timezone=True),nullable=False),
            sa.Column('updated_at',sa.DateTime(timezone=True),nullable=False)]


def upgrade():
    op.create_table('correction_cycles',
        sa.Column('id',sa.String(36),primary_key=True),
        sa.Column('workflow_id',sa.String(36),sa.ForeignKey('generation_workflows.id'),nullable=False),
        sa.Column('review_step_id',sa.String(36),sa.ForeignKey('workflow_steps.id'),nullable=False),
        sa.Column('review_revision',sa.Integer,nullable=False),sa.Column('revision',sa.Integer,nullable=False),
        sa.Column('status',sa.String(16),nullable=False),
        sa.Column('proposal_reserved',sa.Boolean,nullable=False),sa.Column('recheck_reserved',sa.Boolean,nullable=False),
        sa.Column('applied',sa.Boolean,nullable=False),sa.Column('bindings',sa.JSON,nullable=False),
        sa.Column('proposal',sa.JSON,nullable=True),sa.Column('reasons',sa.JSON,nullable=False),
        sa.Column('proposal_attempt_id',sa.String(36),sa.ForeignKey('model_attempts.id')),
        sa.Column('recheck_attempt_id',sa.String(36),sa.ForeignKey('model_attempts.id')),
        *timestamps(),sa.UniqueConstraint('workflow_id','review_step_id','review_revision'),
        sa.CheckConstraint("status IN ('PROPOSE','APPLY','RECHECK','AUTHOR','DONE')"))
    op.create_index('ix_correction_cycles_workflow_id','correction_cycles',['workflow_id'])
    op.create_table('character_entities',
        sa.Column('id',sa.String(36),primary_key=True),
        sa.Column('project_id',sa.String(36),sa.ForeignKey('novel_projects.id'),nullable=False),
        sa.Column('name',sa.String(255),nullable=False),sa.Column('revision',sa.Integer,nullable=False),*timestamps())
    op.create_index('ix_character_entities_project_id','character_entities',['project_id'])
    op.create_table('character_observations',
        sa.Column('id',sa.String(36),primary_key=True),
        sa.Column('project_id',sa.String(36),sa.ForeignKey('novel_projects.id'),nullable=False),
        sa.Column('workflow_id',sa.String(36),sa.ForeignKey('generation_workflows.id'),nullable=False),
        sa.Column('body_id',sa.String(36),sa.ForeignKey('workflow_artifacts.id'),nullable=False),
        sa.Column('summary_id',sa.String(36),sa.ForeignKey('workflow_artifacts.id'),nullable=False),
        sa.Column('body_hash',sa.String(64),nullable=False),sa.Column('observation_key',sa.String(255),nullable=False),
        sa.Column('ordinal',sa.Integer,nullable=False),sa.Column('name',sa.String(255),nullable=False),
        sa.Column('identity',sa.Text,nullable=False),sa.Column('evidence',sa.JSON,nullable=False),
        sa.Column('point_ids',sa.JSON,nullable=False),sa.Column('status',sa.String(16),nullable=False),
        sa.Column('revision',sa.Integer,nullable=False),
        sa.Column('entity_id',sa.String(36),sa.ForeignKey('character_entities.id')),
        sa.Column('chapter_id',sa.String(36),sa.ForeignKey('chapters.id')),
        sa.Column('supersedes_id',sa.String(36),sa.ForeignKey('character_observations.id')),*timestamps(),
        sa.UniqueConstraint('workflow_id','body_hash','observation_key'),
        sa.CheckConstraint("status IN ('CANDIDATE','PENDING','OFFICIAL','INVALIDATED','REJECTED')"))
    for field in ('project_id','workflow_id'):
        op.create_index('ix_character_observations_'+field,'character_observations',[field])


def downgrade():
    for table in ('correction_cycles','character_observations','character_entities'):
        if op.get_bind().execute(sa.text('SELECT count(*) FROM '+table)).scalar():
            raise ValueError('Cannot discard correction or character evidence; restore a backup.')
    for table in ('character_observations','character_entities','correction_cycles'):
        op.drop_table(table)
