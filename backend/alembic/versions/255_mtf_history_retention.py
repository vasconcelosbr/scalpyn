"""Allow owner-configured age-bounded retention; updates remain forbidden.

Revision ID: 255_mtf_history_retention
Revises: 254_profile_latest_index
"""
from alembic import op

revision = '255_mtf_history_retention'
down_revision = '254_profile_latest_index'
branch_labels = None
depends_on = None

def upgrade():
    op.execute("""CREATE OR REPLACE FUNCTION mtf_history_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE policy jsonb;
    BEGIN
      IF TG_OP='DELETE' AND current_setting('app.mtf_retention_user',true)=OLD.user_id::text THEN
        SELECT config_json INTO policy FROM config_profiles
        WHERE user_id=OLD.user_id AND config_type='mtf_history' AND pool_id IS NULL AND is_active IS TRUE
        ORDER BY updated_at DESC NULLS LAST,id DESC LIMIT 1;
        IF policy->>'retention_enabled'='true' AND (policy->>'retention_days')::integer >= 1
           AND OLD.observed_at < transaction_timestamp()-make_interval(days=>(policy->>'retention_days')::integer) THEN
          RETURN OLD;
        END IF;
      END IF;
      RAISE EXCEPTION 'MTF_HISTORY_IMMUTABLE';
    END $$""")

def downgrade():
    op.execute("""CREATE OR REPLACE FUNCTION mtf_history_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN RAISE EXCEPTION 'MTF_HISTORY_IMMUTABLE'; END $$""")
