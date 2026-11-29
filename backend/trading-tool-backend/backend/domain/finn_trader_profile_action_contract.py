"""Owner profile fields FINN may propose changing after a discovery conversation."""

from __future__ import annotations

from typing import Any

from backend.services.trader_profile_service import (
    ASSET_FOCUS_VALUES, BEHAVIOR_FLAG_VALUES, EXPERIENCE_LEVEL_VALUES,
    GOAL_VALUES, RISK_PROFILE_VALUES, TIMEFRAME_VALUES, TRADER_TYPE_VALUES,
    normalize_trader_context,
)

PROFILE_FIELD_OPTIONS = {
    "investment_goals_list": GOAL_VALUES,
    "experience_levels": EXPERIENCE_LEVEL_VALUES,
    "trader_types": TRADER_TYPE_VALUES,
    "risk_profiles": RISK_PROFILE_VALUES,
    "asset_focus": ASSET_FOCUS_VALUES,
    "primary_timeframes": TIMEFRAME_VALUES,
    "behavior_flags": BEHAVIOR_FLAG_VALUES,
}


def validate_profile_fields(fields: dict[str, Any]) -> dict[str, Any]:
    """Reject invented, empty, or unbounded preferences before confirmation."""
    if not isinstance(fields, dict) or not fields:
        raise ValueError("profile_fields_required")
    if set(fields) - (set(PROFILE_FIELD_OPTIONS) | {"trader_context"}):
        raise ValueError("profile_field_unsupported")
    validated: dict[str, Any] = {}
    for key, value in fields.items():
        if key == "trader_context":
            if not isinstance(value, str) or len(value.strip()) > 1000:
                raise ValueError("profile_context_invalid")
            validated[key] = normalize_trader_context(value)
            continue
        if (not isinstance(value, list) or len(value) > 3
                or any(not isinstance(item, str) for item in value)
                or len(set(value)) != len(value)
                or any(item not in PROFILE_FIELD_OPTIONS[key] for item in value)):
            raise ValueError(f"profile_field_invalid:{key}")
        validated[key] = value
    return validated
