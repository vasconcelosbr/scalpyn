"""Coalesced, transactional current MTF requests; historical evidence stays intact."""
from alembic import op

revision = '257_mtf_live_evaluation_jobs'
down_revision = '256_shadow_observation_jobs'
branch_labels = None
depends_on = None


def upgrade():
    op.execute('''CREATE TABLE IF NOT EXISTS mtf_live_evaluation_jobs (
        user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        symbol text NOT NULL, generation bigint NOT NULL DEFAULT 1,
        fingerprint text NOT NULL, reason text NOT NULL,
        status text NOT NULL DEFAULT 'PENDING',
        requested_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        available_at timestamptz NOT NULL DEFAULT now(),
        dispatched_at timestamptz, started_at timestamptz, finished_at timestamptz,
        lease_until timestamptz, attempts integer NOT NULL DEFAULT 0,
        superseded_count bigint NOT NULL DEFAULT 0,
        observation_id uuid, error text, timings jsonb NOT NULL DEFAULT '{}',
        PRIMARY KEY(user_id,symbol),
        CHECK(status IN ('PENDING','RUNNING','COMPLETE','UNAVAILABLE','CANCELLED'))
    )''')
    op.execute('''CREATE INDEX IF NOT EXISTS ix_mtf_live_jobs_pending
        ON mtf_live_evaluation_jobs(available_at,requested_at)
        WHERE status IN ('PENDING','RUNNING','UNAVAILABLE')''')
    op.execute('''CREATE INDEX IF NOT EXISTS ix_mtf_live_jobs_recovery
        ON mtf_live_evaluation_jobs(lease_until) WHERE lease_until IS NOT NULL''')


def downgrade():
    op.execute('DROP TABLE IF EXISTS mtf_live_evaluation_jobs')
