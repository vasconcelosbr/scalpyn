"""Durable prospective MTF -> Shadow delivery, without historical backfill.

Revision ID: 256_shadow_observation_jobs
Revises: 255_mtf_history_retention
"""
from alembic import op

revision = '256_shadow_observation_jobs'
down_revision = '255_mtf_history_retention'
branch_labels = None
depends_on = None


def upgrade():
    op.execute('''CREATE TABLE IF NOT EXISTS shadow_observation_jobs (
        observation_id uuid PRIMARY KEY REFERENCES mtf_history_observations(id) ON DELETE CASCADE,
        user_id uuid NOT NULL, symbol text NOT NULL,
        status text NOT NULL DEFAULT 'PENDING', reason text,
        shadow_id uuid, attempts integer NOT NULL DEFAULT 0,
        created_at timestamptz NOT NULL DEFAULT now(), expires_at timestamptz NOT NULL,
        available_at timestamptz NOT NULL DEFAULT now(), dispatched_at timestamptz,
        processed_at timestamptz,
        CHECK (status IN ('PENDING','CAPTURED','SKIPPED'))
    )''')
    op.execute('''CREATE INDEX IF NOT EXISTS ix_shadow_observation_jobs_pending
        ON shadow_observation_jobs(available_at, created_at) WHERE status='PENDING' ''')


def downgrade():
    op.execute('DROP TABLE IF EXISTS shadow_observation_jobs')
