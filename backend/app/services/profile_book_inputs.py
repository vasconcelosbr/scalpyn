"""Request a real Gate book only for explicitly declared book-depth blocks."""
import logging
import math
import os

from .canonical_indicator_config import load_canonical_indicator_config
from .market_data_service import market_data_service
from ..utils.bounded_async import bounded_map

logger = logging.getLogger(__name__)


async def prepare_profile_book_inputs(db, assets, profile):
    # PROFILE_DECLARED_BOOK_SNAPSHOT: a candle-tagged metadata copy cannot
    # establish book provenance. Never relabel it or refresh its timestamp.
    wanted = any(
        ref.get('indicator', ref.get('field')) == 'orderbook_depth_usdt'
        and ref.get('source') == 'live_order_book'
        and ref.get('source_provider') == 'gate'
        and ref.get('provider_policy_id') == 'observed_order_book_v1'
        for block in (profile.get('block_rules') or {}).get('blocks', [])
        if block.get('enabled', True) is not False
        for condition in block.get('conditions', [])
        if condition.get('enabled', True) is not False
        for ref in ((condition.get('resolved_operands') or {}).values()
                    if condition.get('type') == 'comparison' else [condition])
    )
    pending = [a for a in assets if not a.get('is_futures') and not a.get('_profile_book_loaded')]
    if not wanted or not pending or db is None:
        return assets
    try:
        config, _ = await load_canonical_indicator_config(db)
        depth = (config.get('market_data_fallback') or {}).get('orderbook_depth_levels')
        if not isinstance(depth, int) or isinstance(depth, bool) or depth <= 0:
            return assets
    except Exception:
        logger.exception('[PROFILE_BOOK] producer configuration unavailable')
        return assets
    # Reuse the collector's bounded network concurrency and resilient cache.
    concurrency = max(1, min(8, int(os.environ.get('COLLECT_5M_BATCH_SIZE', '4'))))
    async def fetch(asset):
        updated = {**asset, '_profile_book_loaded': True}
        try:
            book = await market_data_service.fetch_raw_orderbook(asset['symbol'], limit=depth)
            metrics = market_data_service._extract_orderbook_metrics(book, depth=depth)
            value, timestamp = metrics.get('orderbook_depth_usdt'), metrics.get('_source_timestamp')
            if timestamp and value is not None and math.isfinite(value) and value >= 0:
                updated['_profile_book_candidates'] = [{
                    'indicator': 'orderbook_depth_usdt', 'actual': value,
                    'source': 'live_order_book', 'source_provider': 'gate',
                    'provider_policy_id': 'observed_order_book_v1', 'snapshot': True,
                    'source_timestamp': timestamp, 'computed_at': timestamp,
                    'available_at': timestamp, 'depth_levels': depth,
                }]
        except Exception:
            logger.exception('[PROFILE_BOOK] snapshot unavailable symbol=%s', asset.get('symbol'))
        return updated
    loaded = dict(zip([a['symbol'] for a in pending], await bounded_map(fetch, pending, concurrency)))
    return [loaded.get(a['symbol'], a) if not a.get('is_futures') else a for a in assets]
