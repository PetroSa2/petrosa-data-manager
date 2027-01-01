"""
Repository for configuration management and audit trails.
"""

import json
import logging
from datetime import datetime, timezone

try:
    from datetime import UTC
except ImportError:
    from datetime import timezone

    UTC = timezone.utc  # noqa: UP017
from typing import Any

from prometheus_client import Counter
from pymongo.errors import DuplicateKeyError

from data_manager.db.repositories.base_repository import BaseRepository
from data_manager.models.config import ConfigAudit, ConfigurationDocument

logger = logging.getLogger(__name__)
LEGACY_STRATEGY_CONFIG_READS = Counter(
    "legacy_strategy_configs_reads_total",
    "Reads served from the retired strategy_configs collection",
)


class ConfigReadError(RuntimeError):
    """A stored config could not be read, so what it holds is unknown."""


class ConfigWriteError(RuntimeError):
    """A config save failed part-way, so whether it is stored is unknown."""


class ConfigConflictError(RuntimeError):
    """Another write changed the stored config since it was read; nothing was written."""

    def __init__(self) -> None:
        super().__init__(
            "the config was changed by another write at the same moment; "
            "nothing was saved, read it again"
        )


def _check_version(existing: dict[str, Any] | None, expected: int | None) -> None:
    """Refuse a write whose caller built it on another version than the stored one."""
    if expected is not None and (existing or {}).get("version", 0) != expected:
        raise ConfigConflictError


async def _save_over(
    collection: Any, existing: dict[str, Any] | None, first_id: str, doc: dict[str, Any]
) -> None:
    """Store ``doc`` only if the collection still holds ``existing`` (``None``: nothing), in one step.

    Data-manager runs in more than one pod, so the database decides who came first. A first write has a fixed
    ``_id``: of two, the database refuses one.
    shortcut: writes through the generic gateway do not use this check; a first write there, at the same moment,
    can leave a second document. Move those writers to the config routes to close it.
    """
    if existing is None:
        read: dict[str, Any] = {"_id": first_id, "version": None}
    else:
        # A deleted and newly created config can have the same version again, not the same time
        read = {k: existing.get(k) for k in ("_id", "version", "updated_at")}
    try:
        result = await collection.replace_one(read, doc, upsert=existing is None)
    except DuplicateKeyError as e:
        raise ConfigConflictError from e
    if existing is not None and result.matched_count == 0:
        raise ConfigConflictError


def _changed_at(record: dict[str, Any]) -> datetime:
    """When the record was written; one without a time counts as the oldest."""
    value = record.get("changed_at") or datetime.min
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _is_record_of(config: dict[str, Any], record: dict[str, Any]) -> bool:
    """Whether the save that stored ``config`` wrote this audit record.

    petrosa-realtime-strategies keeps the version inside ``new_parameters``. The values are compared too: versions
    start again after a delete.
    """
    stored, recorded = (
        dict(values or {})
        for values in (config.get("parameters"), record.get("new_parameters"))
    )
    stored.pop("version", None)
    inner_version = recorded.pop("version", None)
    versions = {record.get("version", inner_version), config.get("version")}
    # A version missing on one side says nothing
    return stored == recorded and (len(versions) == 1 or None in versions)


class ConfigurationRepository(BaseRepository):
    """
    Repository for managing application and strategy configurations in MongoDB.

    Provides auditing and rollback capabilities.
    """

    async def get_app_config(self) -> dict[str, Any] | None:
        """Get the current application configuration; ``None`` only when none is stored.

        Raises:
            ConfigReadError: no database connection, or the read failed.
        """
        config = await self._read_app_config()
        if config:
            config.pop("_id", None)
        return config

    async def _read_app_config(self) -> dict[str, Any] | None:
        if not self.mongodb or not self.mongodb.is_connected:
            raise ConfigReadError("application config unreadable: not connected")

        try:
            # Application config is a single document in app_config collection
            return await self.mongodb.db.app_config.find_one({})
        except Exception as e:
            logger.error(f"Error fetching app config: {e}")
            raise ConfigReadError("application config unreadable: read failed") from e

    async def upsert_app_config(
        self,
        parameters: dict[str, Any],
        changed_by: str,
        reason: str | None = None,
        expected_version: int | None = None,
    ) -> dict[str, Any] | None:
        """
        Update application configuration and create audit record.

        ``expected_version`` is the version the parameters were built on (0: nothing stored).
        Returns ``None`` when the save failed or was not confirmed.

        Raises:
            ConfigReadError: the stored config cannot be read; nothing was written.
            ConfigConflictError: another write came first; nothing was written.
        """
        if not self.mongodb or not self.mongodb.is_connected:
            raise ConfigReadError("application config unreadable: not connected")

        try:
            now = datetime.now(UTC)
            existing = await self._read_app_config()
            _check_version(existing, expected_version)

            old_params = existing.get("parameters") if existing else None
            version = (existing.get("version", 0) + 1) if existing else 1
            created_at = existing.get("created_at", now) if existing else now

            config_doc = {
                "config_type": "application",
                "parameters": parameters,
                "version": version,
                "created_at": created_at,
                "updated_at": now,
                "changed_by": changed_by,
                "reason": reason,
            }

            # Update current config
            await _save_over(
                self.mongodb.db.app_config, existing, "application", config_doc
            )

            # Create audit record
            audit_record = ConfigAudit(
                config_type="application",
                action="UPDATE" if existing else "CREATE",
                old_parameters=old_params,
                new_parameters=parameters,
                changed_by=changed_by,
                changed_at=now,
                reason=reason,
                version=version,
            )

            await self.mongodb.db.app_config_audit.insert_one(
                audit_record.model_dump(by_alias=True)
            )

            return config_doc

        except (ConfigReadError, ConfigConflictError):
            raise
        except Exception as e:
            logger.error(f"Error upserting app config: {e}")
            return None

    async def get_strategy_config(
        self, strategy_id: str, symbol: str | None = None, side: str | None = None
    ) -> dict[str, Any] | None:
        """Get strategy configuration (global, symbol, or symbol-side); ``None`` only when none is stored.

        Raises:
            ConfigReadError: no database connection, or the read failed.
            ValueError: a side without a symbol.
        """
        config, _ = await self._read_strategy_config(strategy_id, symbol, side)
        if config:
            config.pop("_id", None)
        return config

    async def _read_strategy_config(
        self, strategy_id: str, symbol: str | None, side: str | None
    ) -> tuple[dict[str, Any] | None, bool]:
        """The stored config, and whether it comes from the retired collection."""
        if side is not None and symbol is None:
            raise ValueError("side requires symbol")
        if not self.mongodb or not self.mongodb.is_connected:
            raise ConfigReadError("strategy config unreadable: not connected")

        try:
            if symbol is None:
                collection = self.mongodb.db.strategy_configs_global
                query = {"strategy_id": strategy_id}
            else:
                collection = self.mongodb.db.strategy_configs_symbol
                query = {"strategy_id": strategy_id, "symbol": symbol, "side": side}

            config = await collection.find_one(query)
            retired = False
            if config is None:
                legacy = await self.mongodb.db.strategy_configs.find_one(
                    {"strategy_id": strategy_id, "symbol": symbol, "side": side}
                )
                if legacy is not None:
                    logger.warning(
                        "legacy_strategy_configs_read",
                        extra={
                            "strategy_id": strategy_id,
                            "symbol": symbol,
                            "side": side,
                        },
                    )
                    LEGACY_STRATEGY_CONFIG_READS.inc()
                    config = legacy
                    retired = True
            return config, retired
        except Exception as e:
            logger.error(f"Error fetching strategy config for {strategy_id}: {e}")
            raise ConfigReadError("strategy config unreadable: read failed") from e

    async def upsert_strategy_config(
        self,
        strategy_id: str,
        parameters: dict[str, Any],
        changed_by: str,
        symbol: str | None = None,
        side: str | None = None,
        reason: str | None = None,
        action: str = "UPDATE",
        expected_version: int | None = None,
    ) -> dict[str, Any] | None:
        """Update strategy configuration and create audit record.

        ``expected_version`` is the version the parameters were built on (0: nothing stored).
        Returns ``None`` when the save failed or was not confirmed.

        Raises:
            ConfigReadError: the stored config cannot be read; nothing was written.
            ConfigConflictError: another write came first; nothing was written.
        """
        if not self.mongodb or not self.mongodb.is_connected:
            raise ConfigReadError("strategy config unreadable: not connected")

        try:
            if side is not None and symbol is None:
                raise ValueError("side requires symbol")
            now = datetime.now(UTC)
            existing, retired = await self._read_strategy_config(
                strategy_id, symbol, side
            )
            _check_version(existing, expected_version)

            old_params = existing.get("parameters") if existing else None
            version = (existing.get("version", 0) + 1) if existing else 1
            created_at = existing.get("created_at", now) if existing else now

            config_doc = {
                "config_type": "strategy",
                "strategy_id": strategy_id,
                "symbol": symbol,
                "side": side,
                "parameters": parameters,
                "version": version,
                "created_at": created_at,
                "updated_at": now,
                "changed_by": changed_by,
                "reason": reason,
            }

            collection = (
                self.mongodb.db.strategy_configs_global
                if symbol is None
                else self.mongodb.db.strategy_configs_symbol
            )
            await _save_over(
                collection,
                None if retired else existing,
                json.dumps([strategy_id, symbol, side]),
                config_doc,
            )

            # Create audit record
            audit_record = ConfigAudit(
                config_type="strategy",
                strategy_id=strategy_id,
                symbol=symbol,
                side=side,
                action=action if existing else "CREATE",
                old_parameters=old_params,
                new_parameters=parameters,
                changed_by=changed_by,
                changed_at=now,
                reason=reason,
                version=version,
            )

            await self.mongodb.db.strategy_config_audit.insert_one(
                audit_record.model_dump(by_alias=True)
            )

            return config_doc

        except (ConfigReadError, ConfigConflictError):
            raise
        except Exception as e:
            logger.error(f"Error upserting strategy config: {e}")
            return None

    async def get_audit_trail(
        self,
        config_type: str,
        strategy_id: str | None = None,
        symbol: str | None = None,
        side: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Get audit trail for a configuration."""
        if not self.mongodb or not self.mongodb.is_connected:
            return []

        try:
            collection_name = (
                "app_config_audit"
                if config_type == "application"
                else "strategy_config_audit"
            )
            collection = self.mongodb.db[collection_name]

            query = {}
            if strategy_id:
                query["strategy_id"] = strategy_id
            if symbol:
                query["symbol"] = symbol
            if side:
                query["side"] = side

            cursor = collection.find(query).sort("changed_at", -1).limit(limit)
            records = await cursor.to_list(length=limit)

            for record in records:
                record["_id"] = str(record["_id"])
                if "changed_at" in record and isinstance(
                    record["changed_at"], datetime
                ):
                    record["changed_at"] = record["changed_at"].isoformat()

            return records
        except Exception as e:
            logger.error(f"Error fetching audit trail: {e}")
            return []

    async def rollback(
        self,
        config_type: str,
        changed_by: str,
        strategy_id: str | None = None,
        symbol: str | None = None,
        side: str | None = None,
        target_version: int | None = None,
        reason: str | None = None,
    ) -> tuple[bool, str | None, dict[str, Any] | None]:
        """Rollback configuration to a previous version.

        Returns ``(False, reason, None)`` only for a request that cannot be met.

        Raises:
            ConfigReadError: no database connection, or a read failed; nothing was written.
            ConfigWriteError: the save failed or was not confirmed.
            ConfigConflictError: another write came first; nothing was written.
        """
        if side is not None and symbol is None:
            return False, "side requires symbol", None
        if not self.mongodb or not self.mongodb.is_connected:
            raise ConfigReadError("config history unreadable: not connected")

        try:
            # Read before the history: "previous" is only right while this version is the stored one
            current = (
                await self.get_app_config()
                if config_type == "application"
                else await self.get_strategy_config(strategy_id or "", symbol, side)
            ) or {}

            # 1. Find the target version parameters
            collection_name = (
                "app_config_audit"
                if config_type == "application"
                else "strategy_config_audit"
            )
            collection = self.mongodb.db[collection_name]

            query: dict[str, Any] = {}
            if config_type != "application":
                # null also matches a record without the field
                query = {"strategy_id": strategy_id, "symbol": symbol, "side": side}
                if symbol is not None:
                    # Older symbol records lack the field: their side is unknown
                    query["side"] = {"$eq": side, "$exists": True}

            if target_version:
                query["version"] = target_version
                target_record = await collection.find_one(query)
            else:
                # Times saved through the generic gateway are text, which the database sorts apart from dates
                records = []
                for times in ({"$type": "string"}, {"$not": {"$type": "string"}}):
                    cursor = collection.find({**query, "changed_at": times})
                    cursor = cursor.sort("changed_at", -1).limit(2)
                    records += await cursor.to_list(length=2)
                records.sort(key=_changed_at, reverse=True)
                # A save writes its record last: the newest one can still belong to an older version.
                # Nothing stored (deleted): the newest one is passed over, as the config it was for is gone
                if records and (not current or _is_record_of(current, records[0])):
                    records.pop(0)
                target_record = records[0] if records else None

            if not target_record:
                return False, "No previous version found to rollback to", None

            target_params = target_record.get("new_parameters")
            if not target_params:
                return False, "Target version has no parameters", None

            # 2. Apply the parameters as a new version
            rollback_reason = (
                reason or f"Rollback to version {target_record.get('version')}"
            )

            if config_type == "application":
                result = await self.upsert_app_config(
                    parameters=target_params,
                    changed_by=changed_by,
                    reason=rollback_reason,
                    expected_version=current.get("version", 0),
                )
            else:
                result = await self.upsert_strategy_config(
                    strategy_id=strategy_id,
                    parameters=target_params,
                    changed_by=changed_by,
                    symbol=symbol,
                    side=side,
                    reason=rollback_reason,
                    action="ROLLBACK",
                    expected_version=current.get("version", 0),
                )

            if result:
                return True, None, result
            raise ConfigWriteError(
                "rollback not confirmed: it may have been saved, read the config first"
            )

        except (ConfigReadError, ConfigWriteError, ConfigConflictError):
            raise
        except Exception as e:  # the two saves above catch their own errors
            logger.error(f"Error reading config history for a rollback: {e}")
            raise ConfigReadError("config history unreadable: read failed") from e
