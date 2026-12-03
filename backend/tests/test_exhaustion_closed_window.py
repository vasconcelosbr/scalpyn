"""EXHAUSTION_CLOSED_WINDOW_REGRESSION: exercise the actual per-symbol SQL."""
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.services.configurable_exhaustion import default_exhaustion
from app.services.exhaustion_runtime import prepare_user_exhaustion

CLOSE = datetime(2026, 12, 3, 3, 0, tzinfo=timezone.utc)


class CandleDB:
    """Execute the production lateral subquery against a real SQL fixture.

    SQLite has no LATERAL; bind its outer symbol for this single-symbol case.
    Selection, WHERE eligibility, ordering and LIMIT remain the production SQL.
    """
    def __init__(self, problem):
        self.conn = sqlite3.connect(':memory:')
        self.conn.row_factory = sqlite3.Row
        self.conn.execute('''CREATE TABLE ohlcv (symbol TEXT, market_type TEXT,
            timeframe TEXT, time TEXT, open REAL, high REAL, low REAL, close REAL,
            volume REAL, exchange TEXT, is_closed BOOLEAN, ingested_at TEXT,
            capture_contract_version TEXT)''')
        for i in range(61):
            opened = CLOSE-timedelta(minutes=15*(61-i))
            row = ['TEST_USDT', 'spot', '15m', opened.isoformat(), 100+i, 102+i,
                   98+i, 101+i, 20+i, 'gate.io', True,
                   (opened+timedelta(minutes=15,seconds=1)).isoformat(), 'canonical-v1']
            if i == 60:
                if problem == 'unsettled': row[10] = False
                if problem == 'future_ingestion': row[11] = (CLOSE+timedelta(seconds=300)).isoformat()
                if problem == 'pending_provenance': row[12] = None
            if problem == 'bad_identity' and i == 50: row[12] = None
            if problem == 'gap' and i == 50: continue
            self.conn.execute('INSERT INTO ohlcv VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)', row)
            if problem == 'foreign_duplicate' and i == 60:
                row[9] = 'other-exchange'
                self.conn.execute('INSERT INTO ohlcv VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)', row)

    async def execute(self, statement, params):
        query = re.search(r'CROSS JOIN LATERAL \((SELECT.*?)\) c', str(statement), re.S).group(1)
        query = query.replace('symbols.symbol', ':symbol')
        params = {**params, 'symbol': params['symbols'][0],
                  'cutoff': params['cutoff'].isoformat()}
        if 'evaluated_at' in params:
            params['evaluated_at'] = params['evaluated_at'].isoformat()
        result = []
        for row in self.conn.execute(query, params):
            item = dict(row, symbol=params['symbol'])
            item['time'] = datetime.fromisoformat(item['time'])
            item['ingested_at'] = datetime.fromisoformat(item['ingested_at'])
            item['is_closed'] = bool(item['is_closed'])
            result.append(item)
        return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: result))


@pytest.mark.asyncio
@pytest.mark.parametrize('problem', ['unsettled', 'future_ingestion', 'pending_provenance', 'foreign_duplicate', 'none', 'gap', 'bad_identity'])
async def test_last_closed_window_remains_valid_during_settlement(problem):
    db = CandleDB(problem)
    cfg = default_exhaustion(); cfg['timeframe'] = '15m'
    for component in cfg['components']:
        component['source'].update(timeframe='15m', max_age_seconds=1200)
    result = (await prepare_user_exhaustion(db, [{'symbol':'TEST_USDT'}], cfg, 'alice',
        evaluated_at=CLOSE+timedelta(seconds=180)))[0]['_entry_exhaustion']
    assert (result['status'] == 'VALID') is (problem not in ['gap', 'bad_identity'])
    if problem in ['unsettled','future_ingestion','pending_provenance']:
        assert result['components'][0]['operand']['source_timestamp'] == (CLOSE-timedelta(minutes=15)).isoformat()
        expired = (await prepare_user_exhaustion(db, [{'symbol':'TEST_USDT'}], cfg, 'alice',
            evaluated_at=CLOSE+timedelta(seconds=301)))[0]['_entry_exhaustion']
        # The unconfirmed candle cannot keep the previous closed sample alive.
        if problem in ['unsettled','pending_provenance']:
            assert expired['score'] is None
            assert any('STALE_SOURCE' in reason for reason in expired['reason_codes'])
        else:
            # The committed sample becomes eligible only after its ingestion.
            assert expired['status'] == 'VALID'
            assert expired['components'][0]['operand']['source_timestamp'] == CLOSE.isoformat()
    db.conn.close()
