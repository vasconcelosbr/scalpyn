"""Append-only spot research, isolated from spot and operational profiles.

Revises: 258_mtf_pattern_analysis
"""
from alembic import op
revision = "259_mtf_spot_study"
down_revision = "258_mtf_pattern_analysis"
branch_labels = None
depends_on = None

def upgrade():
    op.execute("""CREATE TABLE mtf_study_versions (
        user_id uuid NOT NULL REFERENCES users(id), spec_hash text NOT NULL,
        config jsonb NOT NULL, source_hash text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY(user_id,spec_hash))""")
    op.execute("""CREATE TABLE mtf_study_snapshots (
        id text PRIMARY KEY, user_id uuid NOT NULL REFERENCES users(id), spec_hash text NOT NULL,
        exchange text NOT NULL, market text NOT NULL CHECK(market='spot'), contract text NOT NULL,
        settle text NOT NULL, price_type text NOT NULL, timeframe text NOT NULL,
        candle_close_at bigint NOT NULL, observed_bucket bigint NOT NULL, source text NOT NULL, producer_version text NOT NULL,
        available_at_observed double precision NOT NULL, payload jsonb NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        FOREIGN KEY(user_id,spec_hash) REFERENCES mtf_study_versions(user_id,spec_hash),
        UNIQUE(user_id,spec_hash,exchange,market,contract,settle,price_type,timeframe,candle_close_at,observed_bucket,source,producer_version))""")
    op.execute("""CREATE TABLE mtf_study_decisions (
        id text PRIMARY KEY,user_id uuid NOT NULL REFERENCES users(id),spec_hash text NOT NULL,
        run_id text NOT NULL,contract text NOT NULL,candle_close_at bigint NOT NULL,observed_bucket bigint NOT NULL,
        decision_time double precision NOT NULL,payload jsonb NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        FOREIGN KEY(user_id,spec_hash) REFERENCES mtf_study_versions(user_id,spec_hash),
        UNIQUE(user_id,spec_hash,contract,observed_bucket))""")
    op.execute("""CREATE TABLE mtf_study_labels (
        decision_id text NOT NULL REFERENCES mtf_study_decisions(id),scenario text NOT NULL,
        label_resolved_at double precision NOT NULL,label_available_at double precision NOT NULL,
        payload jsonb NOT NULL,PRIMARY KEY(decision_id,scenario),
        CHECK(label_available_at>=label_resolved_at))""")
    op.execute("CREATE INDEX ix_mtf_study_recent ON mtf_study_decisions(user_id,spec_hash,candle_close_at DESC)")
    op.execute("CREATE INDEX ix_mtf_study_sources ON mtf_study_snapshots(user_id,spec_hash,source,candle_close_at DESC)")
    op.execute("""CREATE FUNCTION mtf_study_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'MTF study evidence is append-only'; END $$""")
    for table in ("mtf_study_versions","mtf_study_snapshots","mtf_study_decisions","mtf_study_labels"):
        op.execute(f"CREATE TRIGGER immutable_evidence BEFORE UPDATE OR DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION mtf_study_immutable()")

def downgrade():
    for table in ("mtf_study_labels","mtf_study_decisions","mtf_study_snapshots","mtf_study_versions"):
        op.execute("DROP TABLE " + table)
    op.execute("DROP FUNCTION mtf_study_immutable()")
