"""Opt-in disposable local PostgreSQL integration test, never production."""
import os
import importlib.util
from pathlib import Path
import uuid
import pytest
from sqlalchemy import create_engine,text
from sqlalchemy.engine import make_url
from alembic.migration import MigrationContext
from alembic.operations import Operations

URL=os.environ.get("MTF_STUDY_TEST_DB_URL")
pytestmark=pytest.mark.skipif(not URL,reason="disposable local PostgreSQL required")

def test_migration_identity_append_only_and_label_clock():
    parsed=make_url(URL)
    assert parsed.host in ("127.0.0.1","localhost") and parsed.database=="mtf_study_test"
    engine=create_engine(URL)
    schema="study_test_"+uuid.uuid4().hex
    spec=importlib.util.spec_from_file_location("study_migration",Path(__file__).parents[1]/"alembic/versions/259_mtf_spot_study.py")
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    with engine.connect() as conn:
        transaction=conn.begin()
        try:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            conn.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            conn.execute(text("CREATE TABLE users(id uuid PRIMARY KEY)"))
            with Operations.context(MigrationContext.configure(conn)):module.upgrade()
            uid=uuid.uuid4()
            conn.execute(text("INSERT INTO users VALUES(:uid)"),dict(uid=uid))
            conn.execute(text("INSERT INTO mtf_study_versions(user_id,spec_hash,config,source_hash) VALUES(:uid,'s','{}','source')"),dict(uid=uid))
            conn.execute(text("INSERT INTO mtf_study_decisions(id,user_id,spec_hash,run_id,contract,candle_close_at,observed_bucket,decision_time,payload) VALUES('d',:uid,'s','r','BTC_USDT',900,900,901,'{}')"),dict(uid=uid))
            with conn.begin_nested() as savepoint:
                with pytest.raises(Exception,match="append-only"):
                    conn.execute(text("UPDATE mtf_study_decisions SET payload='{}' WHERE id='d'"))
                savepoint.rollback()
            with conn.begin_nested() as savepoint:
                with pytest.raises(Exception):
                    conn.execute(text("INSERT INTO mtf_study_labels VALUES('d','E0',1000,999,'{}')"))
                savepoint.rollback()
            conn.execute(text("INSERT INTO mtf_study_labels VALUES('d','E0',1000,1001,'{}')"))
            assert conn.execute(text("SELECT count(*) FROM mtf_study_labels")).scalar_one()==1
        finally:transaction.rollback()
    engine.dispose()
