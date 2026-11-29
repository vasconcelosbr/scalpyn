"""Real PostgreSQL proof of retention boundaries and immutable recent history."""
import asyncio
import importlib.util
import json
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.schemas.mtf_history import HistoryConfig
from app.services.mtf_history_retention import prune_batch
from test_mtf_chart_postgres import database
from test_mtf_history import Adapter, migrate


def prepare(db):
    migrate(db)
    path = Path(__file__).parents[1] / 'alembic/versions/255_mtf_history_retention.py'
    spec = importlib.util.spec_from_file_location('retention_migration', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(db)):
        module.upgrade()


def insert(db, uid, age):
    oid = uuid4()
    db.execute(sa.text("""INSERT INTO mtf_history_observations
        (id,user_id,watchlist_id,symbol,identity,observed_at,status,quality,payload)
        VALUES (:id,:uid,'l3-consolidated','TEST_USDT',:identity,
        transaction_timestamp()-make_interval(secs=>:age),'WAIT','current',
        jsonb_build_object('operational_effect',false))"""),
        {'id': oid, 'uid': uid, 'identity': str(oid), 'age': age})
    db.execute(sa.text("""INSERT INTO mtf_history_outcomes
        (observation_id,horizon_minutes,due_at) VALUES (:id,15,now())"""), {'id': oid})
    return oid


def policy(db, uid, enabled=True):
    cfg = HistoryConfig(retention_enabled=enabled, retention_days=7, retention_batch_rows=1)
    db.execute(sa.text("""UPDATE config_profiles SET config_json=CAST(:cfg AS jsonb)
        WHERE user_id=:uid AND config_type='mtf_history'"""),
        {'uid': uid, 'cfg': json.dumps(cfg.model_dump())})


def test_retention_defaults_fail_closed():
    assert not HistoryConfig().retention_enabled
    for value in (0, -1):
        with pytest.raises(ValueError):
            HistoryConfig(retention_days=value)


def test_retention_age_boundary_batch_scope_and_disable(database):
    db, uid = database
    prepare(db)
    other = uuid4()
    db.execute(sa.text('INSERT INTO users VALUES (:uid)'), {'uid': other})
    old = insert(db, uid, 7*86400+1)
    old2 = insert(db, uid, 8*86400)
    boundary = insert(db, uid, 7*86400)
    recent = insert(db, uid, 60)
    foreign = insert(db, other, 9*86400)
    adapter = Adapter(db)
    assert asyncio.run(prune_batch(adapter, uid))['status'] == 'disabled'
    policy(db, uid)
    result = asyncio.run(prune_batch(adapter, uid))
    assert result['deleted'] == result['outcomes_deleted'] == 1
    assert db.scalar(sa.text('SELECT count(*) FROM mtf_history_observations WHERE id=:id'), {'id': old2}) == 0
    policy(db, uid, False)
    assert asyncio.run(prune_batch(adapter, uid))['status'] == 'disabled'
    policy(db, uid)
    assert asyncio.run(prune_batch(adapter, uid))['deleted'] == 1
    assert asyncio.run(prune_batch(adapter, uid))['status'] == 'empty'
    assert set(db.execute(sa.text('SELECT id FROM mtf_history_observations')).scalars()) == {boundary, recent, foreign}
    assert db.scalar(sa.text('SELECT count(*) FROM mtf_history_outcomes')) == 3


def test_retention_trigger_blocks_rewrites_and_unscoped_deletion(database):
    db, uid = database
    prepare(db)
    old = insert(db, uid, 8*86400)
    recent = insert(db, uid, 1)
    policy(db, uid)
    # Children must be removed in the same transaction, but this test targets the parent guard.
    db.execute(sa.text('DELETE FROM mtf_history_outcomes'))
    def blocked(sql, oid):
        with pytest.raises(sa.exc.DBAPIError, match='MTF_HISTORY_IMMUTABLE'):
            with db.begin_nested():
                db.execute(sa.text(sql), {'id': oid})
    blocked('DELETE FROM mtf_history_observations WHERE id=:id', old)
    db.execute(sa.text("SELECT set_config('app.mtf_retention_user',:uid,true)"), {'uid': str(uuid4())})
    blocked('DELETE FROM mtf_history_observations WHERE id=:id', old)
    db.execute(sa.text("SELECT set_config('app.mtf_retention_user',:uid,true)"), {'uid': str(uid)})
    blocked('DELETE FROM mtf_history_observations WHERE id=:id', recent)
    blocked("UPDATE mtf_history_observations SET status='CHANGED' WHERE id=:id", old)
    policy(db, uid, False)
    blocked('DELETE FROM mtf_history_observations WHERE id=:id', old)
    assert db.scalar(sa.text('SELECT count(*) FROM mtf_history_observations')) == 2
