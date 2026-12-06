import json
import logging
from uuid import UUID
from typing import Dict, Any, Optional
from sqlalchemy import select, update, insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.config_profile import ConfigProfile, ConfigAuditLog
from ..config import settings

logger = logging.getLogger(__name__)

_VALID_SCHEMES = ("redis://", "rediss://", "unix://")
_DEFAULT_REDIS = object()
# Single owner of the ``config:`` key namespace in Redis (see _get_cache_key).
CONFIG_CACHE_PREFIX = "config:"


def invalidate_config_cache_sync(redis_url: Optional[str] = None, *, client=None, batch: int = 500) -> Optional[int]:
    """Drop every cached config after a direct database write (e.g. a migration).

    The cache is read-through with a TTL, so readers repopulate it from the
    database; nothing is lost. Without this, a migration that edits
    ``config_profiles`` stays invisible for up to the TTL, and a GUI save made
    from the stale copy would silently write the old JSON back. Best effort:
    returns the number of keys removed, or None when Redis is unavailable.
    """
    try:
        if client is None:
            url = (redis_url if redis_url is not None else settings.REDIS_URL or "").strip()
            if not url or not any(url.startswith(s) for s in _VALID_SCHEMES):
                logger.warning("config cache not invalidated: REDIS_URL missing or invalid")
                return None
            import redis as redis_sync
            client = redis_sync.from_url(url)
        removed, pending = 0, []
        for key in client.scan_iter(match=CONFIG_CACHE_PREFIX + "*", count=batch):
            pending.append(key)
            if len(pending) >= batch:
                removed += int(client.unlink(*pending) or 0)
                pending = []
        if pending:
            removed += int(client.unlink(*pending) or 0)
        return removed
    except Exception as exc:
        logger.warning("config cache not invalidated after database write: %s", exc)
        return None


def _make_redis_client():
    """Build async Redis client — returns None if URL is missing or invalid."""
    import redis.asyncio as redis_lib
    url = (settings.REDIS_URL or "").strip()
    if not url:
        logger.warning("REDIS_URL is not set — running config service without cache.")
        return None
    if not any(url.startswith(s) for s in _VALID_SCHEMES):
        logger.warning(
            "REDIS_URL has no recognised scheme (redis://, rediss://, unix://) — "
            "got %r — running without cache.",
            url[:40],
        )
        return None
    try:
        client = redis_lib.from_url(url, decode_responses=True)
        return client
    except Exception as exc:
        logger.warning("Failed to create Redis client (%s) — running without cache.", exc)
        return None


class ConfigService:
    async def validate_shadow_l3_policy(self, db, payload, user_id, pool_id=None):
        from sqlalchemy import text
        from ..schemas.shadow_l3_exit_policy import validate_policy
        if pool_id is not None:
            raise ValueError("Shadow L3 policy is global per user, not pool-scoped")
        policy = validate_policy(payload)
        # Mode changes are explicitly authorized by the authenticated config write
        # and preserved in ConfigAuditLog. Empirical calibration is not an activation gate.

    def __init__(self):
        # Explicit test overrides (including None) remain supported.
        self.redis = _DEFAULT_REDIS
        # Governed reconciliation runs under Celery's synchronous task wrapper,
        # which creates a fresh asyncio loop for every task invocation.  A
        # redis.asyncio client must not be reused across those loops.
        self._strict_redis_factory = _make_redis_client

    async def _cache_client(self):
        if self.redis is not _DEFAULT_REDIS:
            return self.redis
        from .redis_client import get_async_redis
        return await get_async_redis()

    def _get_cache_key(self, config_type: str, user_id: UUID, pool_id: Optional[UUID] = None) -> str:
        if pool_id:
            return f"{CONFIG_CACHE_PREFIX}{user_id}:{pool_id}:{config_type}"
        return f"{CONFIG_CACHE_PREFIX}{user_id}:global:{config_type}"

    async def get_config(self, db: AsyncSession, config_type: str, user_id: UUID, pool_id: Optional[UUID] = None) -> Dict[str, Any]:
        cache_key = self._get_cache_key(config_type, user_id, pool_id)

        client = await self._cache_client()
        if client:
            try:
                cached_config = await client.get(cache_key)
                if cached_config:
                    return json.loads(cached_config)
            except Exception as e:
                logger.warning("Redis cache read failed (skipping cache): %s", e)

        query = select(ConfigProfile).where(
            ConfigProfile.user_id == user_id,
            ConfigProfile.pool_id == pool_id,
            ConfigProfile.config_type == config_type
        )
        result = await db.execute(query)
        profile = result.scalars().first()

        if profile:
            if client:
                try:
                    await client.set(cache_key, json.dumps(profile.config_json), ex=3600)
                except Exception as e:
                    logger.warning("Redis cache write failed (skipping cache): %s", e)
            return profile.config_json

        return {}

    async def update_config(self, db: AsyncSession, config_type: str, user_id: UUID, new_json: Dict[str, Any], changed_by: UUID, pool_id: Optional[UUID] = None, change_description: str = "") -> Dict[str, Any]:
        if config_type == 'mtf_pattern_analysis':
            from ..mtf_patterns.config import StudyConfig
            if pool_id is not None:
                raise ValueError('MTF pattern study is user-scoped')
            new_json = StudyConfig.model_validate(new_json).model_dump()
        if config_type == 'mtf_history':
            from ..schemas.mtf_history import HistoryConfig
            if pool_id is not None:
                raise ValueError('MTF history configuration is user-scoped')
            new_json = HistoryConfig.model_validate(new_json).model_dump()
        if config_type in ("mtf_analysis", "mtf_preferences"):
            from ..schemas.mtf_chart import MTFChartConfig, MTFPreferences
            if pool_id is not None:
                raise ValueError("MTF chart configuration is user-scoped")
            schema = MTFChartConfig if config_type == "mtf_analysis" else MTFPreferences
            new_json = schema.model_validate(new_json).model_dump()
        if config_type == "ohlcv_recovery":
            from ..schemas.ohlcv_recovery import OHLCVRecoveryConfig, require_recovery_owner
            await require_recovery_owner(db, user_id)
            if pool_id is not None:
                raise ValueError("OHLCV recovery is global")
            new_json = OHLCVRecoveryConfig.model_validate(new_json).model_dump()
        if config_type == "ohlcv_comparison":
            from ..schemas.ohlcv_comparison import OHLCVComparisonConfig, require_comparison_owner
            await require_comparison_owner(db, user_id)
            if pool_id is not None:
                raise ValueError("OHLCV comparison is global")
            new_json = OHLCVComparisonConfig.model_validate(new_json).model_dump()
        if config_type == "storage_retention":
            from sqlalchemy import text
            from ..schemas.storage_retention import StorageRetentionConfig
            if pool_id is not None:
                raise ValueError("Storage retention is global")
            if not (await db.execute(text("SELECT EXISTS(SELECT 1 FROM storage_retention_owners WHERE user_id=:uid)"), {"uid": user_id})).scalar():
                raise ValueError("Storage retention operator authorization required")
            new_json = StorageRetentionConfig.model_validate(new_json).model_dump()
        if config_type == "ml":
            from app.ml.l3_managed_exit import definition, configured_certification
            definition(new_json)  # Invalid costs or partial contracts never reach production config.
            if configured_certification(new_json) and definition(new_json) is None:
                raise ValueError("l3_label_certification_requires_managed_exit_contract")
            if new_json.get("ml_l3_dataset_valid_from") not in (None, ""):
                from app.ml.dataset_config import MLDatasetConfigError, parse_required_ml_dataset_valid_from
                try:
                    parse_required_ml_dataset_valid_from({"ml_dataset_valid_from": new_json["ml_l3_dataset_valid_from"]})
                except MLDatasetConfigError as exc:
                    raise ValueError(f"invalid ml_l3_dataset_valid_from: {exc}") from exc
        if config_type == "shadow_l3_exit_runtime":
            from ..schemas.shadow_l3_exit_runtime import ShadowL3ExitRuntimeConfig
            if pool_id is not None:
                raise ValueError("shadow_l3_exit_runtime is global per user")
            new_json = ShadowL3ExitRuntimeConfig.model_validate(new_json).model_dump()
        if config_type == "shadow_l3_exit_policy":
            await self.validate_shadow_l3_policy(db, new_json, user_id, pool_id)
            from ..schemas.shadow_l3_exit_policy import validate_policy
            new_json = validate_policy(new_json).model_dump()
        query = select(ConfigProfile).where(
            ConfigProfile.user_id == user_id,
            ConfigProfile.pool_id == pool_id,
            ConfigProfile.config_type == config_type
        )
        result = await db.execute(query)
        profile = result.scalars().first()

        if config_type == 'score':
            from .score_catalog import validate_rules
            from .configurable_exhaustion import validate_exhaustion
            new_json = dict(new_json)
            if 'entry_exhaustion' not in new_json and profile and (profile.config_json or {}).get('entry_exhaustion'):
                new_json['entry_exhaustion'] = profile.config_json['entry_exhaustion']
            if 'entry_exhaustion' in new_json:
                if pool_id is not None:
                    raise ValueError('Exhaustion configuration is global per user')
                new_json['entry_exhaustion'] = validate_exhaustion(new_json['entry_exhaustion'])
            if 'scoring_rules' in new_json:
                validate_rules(new_json['scoring_rules'], existing_rules=(profile.config_json or {}).get('scoring_rules',[]) if profile else [])
        previous_json = None

        if profile:
            previous_json = profile.config_json
            profile.config_json = new_json
        else:
            profile = ConfigProfile(
                user_id=user_id,
                pool_id=pool_id,
                config_type=config_type,
                config_json=new_json
            )
            db.add(profile)
        await db.flush()

        audit_log = ConfigAuditLog(
            config_id=profile.id,
            changed_by=changed_by,
            previous_json=previous_json,
            new_json=new_json,
            change_description=change_description
        )
        db.add(audit_log)

        if config_type == 'mtf_analysis':
            from .mtf_live_jobs import config_changed
            await config_changed(db, user_id, MTFChartConfig.model_validate(new_json))
        await db.commit()

        if config_type == 'mtf_analysis':
            from .mtf_live_jobs import publish_after_commit
            await publish_after_commit(db, user_id)

        cache_key = self._get_cache_key(config_type, user_id, pool_id)
        client = await self._cache_client()
        if client:
            try:
                await client.delete(cache_key)
            except Exception as e:
                logger.warning("Redis cache invalidation failed (skipping): %s", e)

        return new_json

    async def invalidate_cache(
        self,
        config_type: str,
        user_id: UUID,
        pool_id: Optional[UUID] = None,
        *,
        strict: bool = False,
    ) -> bool:
        """Invalidate a config key and report whether Redis confirmed it.

        Existing callers remain fail-open by default.  Governed writes use
        ``strict=True`` because they may only record reconciliation as complete
        after Redis accepted the delete command.
        """
        redis_client = self._strict_redis_factory() if strict else await self._cache_client()
        if redis_client is None:
            if strict:
                raise RuntimeError("Redis cache client is unavailable")
            return False
        cache_key = self._get_cache_key(config_type, user_id, pool_id)
        try:
            await redis_client.delete(cache_key)
        except Exception as e:
            if strict:
                raise
            logger.warning("Redis cache invalidation failed (config will expire on TTL): %s", e)
            return False
        finally:
            if strict:
                close = getattr(redis_client, "aclose", None)
                if close is None:
                    close = getattr(redis_client, "close", None)
                if close is not None:
                    try:
                        closed = close()
                        if hasattr(closed, "__await__"):
                            await closed
                    except Exception as close_error:
                        logger.warning(
                            "Redis strict cache client close failed: %s",
                            close_error,
                        )
        return True


config_service = ConfigService()
