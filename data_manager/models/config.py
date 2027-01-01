"""
Pydantic models for configuration and audit trails.
"""

from datetime import datetime, timezone

try:
    from datetime import UTC
except ImportError:
    from datetime import timezone

    UTC = timezone.utc  # noqa: UP017
from typing import Any, Optional
from uuid import uuid4

from pydantic import BaseModel, Field


class ConfigAudit(BaseModel):
    """Configuration audit record."""

    id: str = Field(default_factory=lambda: str(uuid4()), alias="_id")
    config_type: str = Field(
        ..., description="Type of config: 'application' or 'strategy'"
    )
    strategy_id: str | None = Field(None, description="Strategy identifier")
    symbol: str | None = Field(None, description="Trading symbol")
    side: str | None = Field(None, description="Position side of a symbol override")
    action: str = Field(
        ..., description="Action: 'CREATE', 'UPDATE', 'DELETE', 'ROLLBACK'"
    )
    old_parameters: dict[str, Any] | None = Field(None, description="Previous values")
    new_parameters: dict[str, Any] | None = Field(None, description="New values")
    changed_by: str = Field(..., description="Who made the change")
    changed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    reason: str | None = Field(None, description="Reason for change")
    version: int = Field(..., description="Configuration version after change")


class ConfigurationDocument(BaseModel):
    """Generic configuration document for storage."""

    config_type: str
    strategy_id: str | None = None
    symbol: str | None = None
    parameters: dict[str, Any]
    version: int = 1
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    changed_by: str
    reason: str | None = None
