"""Independent observational MTF research; no trading table changes."""

from alembic import op

revision = "258_mtf_pattern_analysis"
down_revision = "257_mtf_live_evaluation_jobs"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        """CREATE TABLE mtf_pattern_requests (
        id uuid PRIMARY KEY, user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        identity text NOT NULL, symbol text NOT NULL, timeframe text NOT NULL,
        kind text NOT NULL CHECK(kind IN ('ANALYZE','CALIBRATE')),
        cutoff bigint NOT NULL, study jsonb NOT NULL, source_config jsonb NOT NULL,
        status text NOT NULL CHECK(status IN ('PENDING','QUEUED','RUNNING','COMPLETE','UNAVAILABLE','CANCELLED')),
        requested_at timestamptz NOT NULL DEFAULT now(), started_at timestamptz, finished_at timestamptz,
        available_at timestamptz NOT NULL DEFAULT now(), lease_until timestamptz, lease_id uuid,
        attempts integer NOT NULL DEFAULT 0, error text, result jsonb,
        UNIQUE(user_id,identity))"""
    )
    op.execute(
        "CREATE INDEX ix_mtf_pattern_pending ON mtf_pattern_requests(available_at,requested_at) WHERE status IN ('PENDING','QUEUED','RUNNING')"
    )
    op.execute(
        """CREATE TABLE mtf_pattern_datasets (
        hash text PRIMARY KEY, manifest jsonb NOT NULL, artifact_key text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now())"""
    )
    op.execute(
        "CREATE INDEX ix_mtf_pattern_dataset_identity ON mtf_pattern_datasets((manifest->>'identity'))"
    )
    op.execute(
        """CREATE TABLE mtf_pattern_snapshots (
        id uuid PRIMARY KEY REFERENCES mtf_pattern_requests(id) ON DELETE CASCADE,
        user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE, symbol text NOT NULL,
        timeframe text NOT NULL, study_hash text NOT NULL, source_hash text NOT NULL,
        cutoff bigint NOT NULL, dataset_hash text REFERENCES mtf_pattern_datasets(hash),
        artifact_key text NOT NULL, summary jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now())"""
    )
    op.execute(
        """CREATE INDEX ix_mtf_pattern_snapshot_lookup ON mtf_pattern_snapshots(user_id,symbol,timeframe,study_hash,source_hash,cutoff DESC)"""
    )
    op.execute(
        """CREATE TABLE mtf_pattern_events (
        user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE, symbol text NOT NULL,
        formation_id text NOT NULL, cutoff bigint NOT NULL, state text NOT NULL,
        payload jsonb NOT NULL, snapshot_id uuid NOT NULL REFERENCES mtf_pattern_snapshots(id) ON DELETE CASCADE,
        PRIMARY KEY(user_id,symbol,formation_id,cutoff))"""
    )
    op.execute(
        """CREATE TABLE mtf_pattern_models (
        id uuid PRIMARY KEY REFERENCES mtf_pattern_requests(id) ON DELETE CASCADE,
        user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE, symbol text NOT NULL,
        timeframe text NOT NULL, study_hash text NOT NULL, source_hash text NOT NULL,
        dataset_hash text REFERENCES mtf_pattern_datasets(hash), cutoff bigint NOT NULL,
        status text NOT NULL, artifact_key text NOT NULL, report jsonb NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now())"""
    )
    op.execute(
        """CREATE INDEX ix_mtf_pattern_model_lookup ON mtf_pattern_models(user_id,symbol,timeframe,study_hash,source_hash,cutoff DESC)"""
    )


def downgrade():
    for table in (
        "mtf_pattern_models",
        "mtf_pattern_events",
        "mtf_pattern_snapshots",
        "mtf_pattern_datasets",
        "mtf_pattern_requests",
    ):
        op.execute("DROP TABLE " + table)
