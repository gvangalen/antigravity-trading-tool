from __future__ import annotations

import logging
import math
import re
from datetime import date, datetime, timedelta, timezone
from time import perf_counter
from typing import Any, Iterable

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import func, select

from backend.infrastructure.models import MacroData, MarketData, Watchlist
from backend.infrastructure.repositories.macro_data_repository import MacroDataRepository
from backend.infrastructure.repositories.market_data_repository import MarketDataRepository
from backend.infrastructure.repositories.score_repository import ScoreRepository
from backend.infrastructure.repositories.technical_data_repository import TechnicalDataRepository
from backend.infrastructure.repositories.user_repository import UserRepository
from backend.services.asset_catalog_service import AssetCatalogService
from backend.services.macro_data_service import MacroDataService
from backend.services.market_data_service import MarketDataService
from backend.services.score_service import ScoreService
from backend.services.technical_data_service import TechnicalDataService
from backend.utils.scoring_utils import MACRO_HISTORY_SCOPE_VERSION, score_source_is_fresh

logger = logging.getLogger(__name__)

PERIOD_DAYS = {"day": 1, "week": 7, "month": 30, "quarter": 90}
STALE_AFTER_SECONDS = {
    "quote": 5 * 60,
    "day": 36 * 60 * 60,
    "week": 9 * 24 * 60 * 60,
    "month": 35 * 24 * 60 * 60,
    "quarter": 100 * 24 * 60 * 60,
}
DEFAULT_WEIGHTS = {"market": 1 / 3, "macro": 1 / 3, "technical": 1 / 3}


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _as_utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=value.tzinfo or timezone.utc)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.replace(tzinfo=parsed.tzinfo or timezone.utc)
        except ValueError:
            return None
    return None


def _freshness(as_of: Any, threshold_seconds: int, source: str) -> dict[str, Any]:
    timestamp = _as_utc(as_of)
    age_seconds = None
    if timestamp is not None:
        age_seconds = max(0, int((datetime.now(timezone.utc) - timestamp).total_seconds()))
    return {
        "source": source,
        "as_of": _iso(as_of),
        "stale": age_seconds is None or age_seconds > threshold_seconds,
        "age_seconds": age_seconds,
        "status": "available" if timestamp is not None else "insufficient_data",
    }


def _number(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _normalized_weights(weights: dict[str, Any] | None) -> dict[str, float]:
    values = {}
    for category, fallback in DEFAULT_WEIGHTS.items():
        value = _number((weights or {}).get(category))
        values[category] = value if value is not None and value >= 0 else fallback
    total = sum(values.values())
    if total <= 0:
        return dict(DEFAULT_WEIGHTS)
    return {category: value / total for category, value in values.items()}


def _weighted_score(scores: dict[str, Any], weights: dict[str, Any] | None) -> float | None:
    normalized = _normalized_weights(weights)
    available = [
        (score, normalized[category])
        for category, raw_score in scores.items()
        if (score := _number(raw_score)) is not None and normalized.get(category, 0) > 0
    ]
    included_weight = sum(weight for _, weight in available)
    if included_weight <= 0:
        return None
    return round(sum(score * weight for score, weight in available) / included_weight, 1)


def _materialize_quote_snapshot(row: Any) -> dict[str, Any]:
    return {
        "price": _number(getattr(row, "price", None)),
        "change_24h": _number(getattr(row, "change_24h", None)),
        "volume": _number(getattr(row, "volume", None)),
        "timestamp": getattr(row, "source_observed_at", None) or getattr(row, "timestamp", None),
        "quote_currency": getattr(row, "quote_currency", None),
        "price_provider": getattr(row, "price_provider", None),
    }


def _keep_watchlist_row(
    row: dict[str, Any],
    pair_symbols: set[str],
    pair_quotes: set[tuple[str, str]],
    legacy_symbols: set[str],
) -> bool:
    if row.get("market_id") is not None or row["symbol"] not in pair_symbols:
        return True
    return (row["symbol"] in legacy_symbols
            and (row["symbol"], row.get("quote_currency")) not in pair_quotes)


def _measurement_order(row: Any) -> tuple[datetime, datetime, int]:
    """Prefer the newest source candle, then the latest stored revision."""
    stored_at = _as_utc(getattr(row, "timestamp", None)) or datetime.min.replace(tzinfo=timezone.utc)
    source_at = _as_utc(getattr(row, "source_observed_at", None)) or stored_at
    return source_at, stored_at, int(getattr(row, "id", None) or 0)


def _latest_by_name(rows: Iterable[Any], name_attr: str) -> list[Any]:
    latest: dict[str, Any] = {}
    for row in rows:
        name = str(getattr(row, name_attr, "") or "").strip()
        if not name:
            continue
        current = latest.get(name)
        if current is None or _measurement_order(row) > _measurement_order(current):
            latest[name] = row
    return sorted(latest.values(), key=lambda item: str(getattr(item, name_attr, "")).lower())


def _score_summary(rows: list[dict[str, Any]], period: str) -> dict[str, Any]:
    scores = [row["score"] for row in rows if row.get("value") is not None and row.get("score") is not None]
    if not scores:
        return {
            "score": None,
            "period": period,
            "basis": "indicator_average",
            "status": "insufficient_data",
            "reason": "no_scored_indicators",
            "sample_size": 0,
        }
    return {
        "score": round(sum(scores) / len(scores), 1),
        "period": period,
        "basis": "indicator_average",
        "status": "available",
        "reason": None,
        "sample_size": len(scores),
    }


def _indicator_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().lower()).strip("_")


def _current_indicator_rows(rows: list[dict[str, Any]], category: str,
                            daily: dict[str, Any] | None,
                            *, symbol: str | None = None) -> list[dict[str, Any]]:
    """Use the same verified daily indicator evidence as the category score."""
    component = (daily or {}).get(category) or {}
    evidence = ((daily or {}).get("indicator_evidence") or {}).get(category) or {}
    if not isinstance(evidence, dict):
        evidence = {}
    projected = []
    for row in rows:
        item = {**row, "score": None, "trend": None,
                "interpretation": None, "action": None}
        # The persisted reading may explain why it was not scored. Keep only
        # this diagnostic, never its unverified score or stale interpretation.
        detail = str(row.get("interpretation") or "").lower()
        if row.get("score") is None and any(marker in detail for marker in (
            "geen scoreregel match", "geen vastgelegde scoreregel",
            "geen gevalideerde scoreregel", "fallback bucket rule",
        )):
            item["score_issue"] = "missing_rule"
        saved = evidence.get(_indicator_key(row.get("name")))
        if (isinstance(saved, dict) and saved.get("rule_origin") in {"custom", "system_template"}
                and (category != "macro" or (
                    saved.get("source_symbol") == str(symbol or "").upper()
                    and saved.get("history_scope_version") == MACRO_HISTORY_SCOPE_VERSION
                ))
                and (component.get("source_status") == "fresh" or saved.get("verified_current") is True)):
            try:
                same_value = math.isclose(float(row["value"]), float(saved["value"]), rel_tol=1e-12)
                row_moment = _as_utc(row.get("source_observed_at"))
                saved_moment = _as_utc(saved.get("source_observed_at"))
                same_moment = (row_moment is not None and saved_moment is not None
                               and row_moment == saved_moment)
                score = float(saved["score"])
            except (KeyError, TypeError, ValueError):
                same_value = same_moment = False
            if same_value and same_moment:
                item.update({
                    "score": score,
                    "trend": saved.get("trend"),
                    "interpretation": saved.get("interpretation"),
                    "action": saved.get("action"),
                    "score_weight": saved.get("weight"),
                    "rule_origin": saved.get("rule_origin"),
                })
        projected.append(item)
    return projected


def _include_configured_rows(
    rows: list[dict[str, Any]],
    configured: Iterable[Any],
) -> list[dict[str, Any]]:
    """Project saved preferences even while their live observation is pending."""
    configs = {
        _indicator_key(getattr(config, "indicator", None)): config
        for config in configured
        if str(getattr(config, "indicator", "") or "").strip()
    }
    visible = []
    for row in rows:
        config = configs.get(_indicator_key(row.get("name")))
        metadata = getattr(config, "config_json", None) or {}
        mode = metadata.get("score_mode", "standard") if config is not None and isinstance(metadata, dict) else None
        visible.append({**row, **({"score_mode": mode} if mode in {"standard", "contrarian", "custom"} else {})})
    visible_keys = {_indicator_key(row.get("name")) for row in visible}
    for config in configs.values():
        name = str(getattr(config, "indicator", "") or "").strip()
        key = _indicator_key(name)
        if not name or key in visible_keys:
            continue
        metadata = getattr(config, "config_json", None) or {}
        mode = metadata.get("score_mode", "standard") if isinstance(metadata, dict) else None
        visible.append({
            "name": name,
            "score_mode": mode if mode in {"standard", "contrarian", "custom"} else None,
            "value": None,
            "score": None,
            "trend": None,
            "interpretation": None,
            "action": None,
            "timestamp": None,
            "sample_size": 0,
            "period_aggregate": False,
            "configured": True,
            "data_status": "pending_refresh",
        })
        visible_keys.add(key)
    return visible


def _enrich_indicator_rows(
    rows: list[dict[str, Any]],
    *,
    period: str,
    threshold: int,
    source: str,
    symbol: str = "BTC",
) -> list[dict[str, Any]]:
    # Older rows may contain a numeric score produced by the generated bucket
    # rule. Do not present that number as an assessed indicator while the
    # background score rebuild catches up.
    rows = [
        {**row, "score": None}
        if "fallback" in str(row.get("interpretation") or "").lower()
        else row
        for row in rows
    ]
    from backend.services.asset_catalog_service import DEFAULT_ASSET_CATALOG
    live_crypto_rsi = (source == "technical_indicators" and period == "day"
                       and DEFAULT_ASSET_CATALOG.get(str(symbol).upper(), {}).get("asset_class") == "crypto")

    def expired_rsi(row: dict[str, Any]) -> bool:
        return (live_crypto_rsi and _indicator_key(row.get("name")) == "rsi"
                and not score_source_is_fresh(
                    "technical", "rsi", _as_utc(row.get("source_observed_at")),
                    symbol=symbol))

    scored = [
        row
        for row in rows
        if row.get("value") is not None and row.get("score") is not None
        and not expired_rsi(row)
    ]
    total_weight = sum(float(row.get("score_weight") or 1) for row in scored)

    enriched = []
    for row in rows:
        available = row.get("value") is not None
        rsi_expired = expired_rsi(row)
        scored_row = available and row.get("score") is not None and not rsi_expired
        data_status = (
            "available" if available else
            "pending_refresh" if row.get("data_status") == "pending_refresh" else
            "insufficient_data"
        )
        payload = dict(row)
        if rsi_expired:
            payload.update({"score": None, "trend": None,
                            "interpretation": None, "action": None})
        freshness = _freshness(row.get("source_observed_at"), threshold, source)
        category = {
            "market_data_indicators": "market",
            "macro_data": "macro",
            "technical_indicators": "technical",
        }.get(source)
        if period == "day" and category:
            freshness["stale"] = not score_source_is_fresh(
                category, str(row.get("name") or ""),
                _as_utc(row.get("source_observed_at")), symbol=symbol,
            )
        coverage = row.get("score_history_coverage") or {}
        if scored_row:
            score_reason = None
        elif not available or not row.get("source_observed_at"):
            score_reason = "missing_source_reading"
        elif coverage and coverage.get("observed_days", 0) < coverage.get("required_days", 5):
            score_reason = "insufficient_dated_history"
        elif freshness["stale"]:
            score_reason = "stale_source"
        elif row.get("score_issue") == "missing_rule" or any(marker in str(row.get("interpretation") or "").lower()
                 for marker in ("geen vastgelegde scoreregel", "geen gevalideerde scoreregel", "fallback")):
            score_reason = "missing_rule"
        else:
            score_reason = "score_pending"
        payload.update({
            "indicator_key": _indicator_key(row.get("name")),
            "period": period,
            "source": source,
            "freshness": freshness,
            "score_unavailable_reason": score_reason,
            "data_status": data_status,
            "score_contribution": {
                "status": "available" if scored_row else "insufficient_data",
                "basis": "verified_indicator_weight" if row.get("score_weight") is not None else "equal_indicator_average",
                "weight": round(float(row.get("score_weight") or 1) / total_weight, 6) if scored_row and total_weight else None,
                "weighted_points": (
                    round(float(row["score"]) * float(row.get("score_weight") or 1) / total_weight, 2)
                    if scored_row and total_weight
                    else None
                ),
            },
        })
        enriched.append(payload)
    return enriched


def _market_row(row: Any) -> dict[str, Any]:
    return {
        "name": row.name,
        "value": _number(row.value),
        "score": _number(row.score),
        "trend": row.trend,
        "interpretation": row.interpretation,
        "action": row.action,
        "timestamp": _iso(row.timestamp),
        "source_observed_at": _iso(getattr(row, "source_observed_at", None)),
        "sample_size": 1,
        "period_aggregate": False,
    }


def _macro_row(row: Any) -> dict[str, Any]:
    return {
        "name": row.name,
        "value": _number(row.value),
        "score": _number(row.score),
        "trend": row.trend,
        "interpretation": row.interpretation,
        "action": row.action,
        "timestamp": _iso(row.timestamp),
        "source_observed_at": _iso(getattr(row, "source_observed_at", None)),
        "sample_size": 1,
        "period_aggregate": False,
    }


def _technical_row(row: Any) -> dict[str, Any]:
    return {
        "name": row.indicator,
        "value": _number(row.value),
        "score": _number(row.score),
        "action": row.advies,
        "interpretation": row.uitleg,
        "timestamp": _iso(row.timestamp),
        "source_observed_at": _iso(getattr(row, "source_observed_at", None)),
        "sample_size": 1,
        "period_aggregate": False,
    }


def _aggregate_by_name(
    rows: Iterable[Any],
    name_attr: str,
    serializer: Any,
) -> list[dict[str, Any]]:
    grouped: dict[str, list[Any]] = {}
    for row in rows:
        name = str(getattr(row, name_attr, "") or "").strip()
        if name:
            grouped.setdefault(name, []).append(row)

    aggregated = []
    for name in sorted(grouped, key=str.lower):
        # Refreshes can revise a value without changing its source candle.
        # Count that candle once, using its newest stored revision.
        by_source: dict[tuple[str, Any], Any] = {}
        for index, row in enumerate(grouped[name]):
            observed = _as_utc(getattr(row, "source_observed_at", None)) or _as_utc(getattr(row, "timestamp", None))
            key = ("source", observed) if observed is not None else ("unknown", getattr(row, "id", None) or index)
            current = by_source.get(key)
            if current is None or _measurement_order(row) > _measurement_order(current):
                by_source[key] = row
        samples = list(by_source.values())
        latest = max(samples, key=_measurement_order)
        payload = serializer(latest)
        values = [_number(getattr(item, "value", None)) for item in samples]
        scores = [_number(getattr(item, "score", None)) for item in samples]
        available_values = [value for value in values if value is not None]
        available_scores = [score for score in scores if score is not None]
        payload.update({
            "value": round(sum(available_values) / len(available_values), 6) if available_values else None,
            "score": round(sum(available_scores) / len(available_scores), 1) if available_scores else None,
            "sample_size": len(samples),
            "period_aggregate": True,
        })
        aggregated.append(payload)
    return aggregated


class WorkspaceDataService:
    """Read-only projection for an asset workspace. It never refreshes data or invokes AI."""

    def __init__(self, session: AsyncSession):
        self.session = session
        self.market = MarketDataRepository(session)
        self.macro = MacroDataRepository(session)
        self.technical = TechnicalDataRepository(session)
        self.market_service = MarketDataService(session)
        self.macro_service = MacroDataService(session)
        self.technical_service = TechnicalDataService(session)
        self.scores = ScoreRepository(session)
        self.users = UserRepository(session)
        self.score_service = ScoreService(self.scores, self.users)

    async def get_asset_workspace(
        self,
        user_id: int,
        symbol: str,
        market_period: str,
        macro_period: str,
        technical_period: str,
        watchlist_symbols: list[str] | None = None,
    ) -> dict[str, Any]:
        total_started = perf_counter()
        timings_ms: dict[str, float] = {}

        async def measure(name: str, factory):
            started = perf_counter()
            value = await factory()
            timings_ms[name] = round((perf_counter() - started) * 1000, 2)
            return value

        symbol = str(symbol or "BTC").upper()
        periods = {
            "market": str(market_period or "day").lower(),
            "macro": str(macro_period or "day").lower(),
            "technical": str(technical_period or "day").lower(),
        }
        periods = {key: value if value in PERIOD_DAYS else "day" for key, value in periods.items()}

        # Resolve the asset scope on this request's session before loading
        # preferences. The preference services otherwise open a second session
        # for the same catalog lookup while this session already owns a pooled
        # connection. Concurrent workspaces can exhaust the pool that way.
        asset_class = None
        if hasattr(self.session, "execute"):
            asset_scope = await measure(
                "asset_scope", lambda: AssetCatalogService(self.session).get_asset(symbol),
            )
            asset_class = str(asset_scope.get("asset_class") or "").strip().lower() or None

        # Repositories share this request's AsyncSession. SQLAlchemy sessions may
        # not provision or execute multiple connections concurrently.
        market_rows = await measure("market_rows", lambda: self._market_rows(user_id, symbol, periods["market"], asset_class=asset_class))
        macro_rows = await measure("macro_rows", lambda: self._macro_rows(user_id, symbol, periods["macro"], asset_class=asset_class))
        await measure("score_history_coverage", lambda: self._add_score_history_coverage(user_id, symbol, market_rows, macro_rows))
        technical_rows = await measure("technical_rows", lambda: self._technical_rows(user_id, symbol, periods["technical"], asset_class=asset_class))
        effective_watchlist_symbols = (
            watchlist_symbols if watchlist_symbols else await self._fetch_user_watchlist_symbols(user_id)
        )
        normalized_watchlist_symbols = list(dict.fromkeys(
            str(item).upper() for item in (effective_watchlist_symbols or [symbol]) if item
        ))[:25]
        quote_map = await measure(
            "quote_snapshot",
            lambda: self._resolve_quote_map(list(dict.fromkeys([symbol, *normalized_watchlist_symbols]))),
        )
        quote_snapshot = quote_map.get(symbol, {})
        master = await measure("master_score", lambda: self.score_service.get_master_score(user_id, symbol))
        daily = await measure("daily_scores", lambda: self._daily_scores(user_id, symbol))
        session = getattr(self, "session", None)
        asset_catalog = await measure(
            "asset_catalog",
            lambda: AssetCatalogService(session).get_assets(list(dict.fromkeys([symbol, *normalized_watchlist_symbols])))
            if session is not None else self._async_empty_dict(),
        )
        asset_meta = asset_catalog.get(symbol, {})

        quote_payload = {
            "price": quote_snapshot.get("price"),
            "change_24h": quote_snapshot.get("change_24h"),
            "volume": quote_snapshot.get("volume"),
            "quote_currency": quote_snapshot.get("quote_currency") or (
                asset_meta.get("quote_currency") if asset_meta.get("asset_class") in {"stock", "etf", "index"} else None
            ),
            "price_provider": quote_snapshot.get("price_provider"),
            **_freshness(quote_snapshot.get("timestamp"), STALE_AFTER_SECONDS["quote"], "market_data"),
        }
        canonical_day = all(period == "day" for period in periods.values())
        market_rows = _current_indicator_rows(market_rows, "market", daily if periods["market"] == "day" else None)
        macro_rows = _current_indicator_rows(macro_rows, "macro", daily if periods["macro"] == "day" else None,
                                            symbol=symbol)
        technical_rows = _current_indicator_rows(technical_rows, "technical", daily if periods["technical"] == "day" else None)
        categories = {
            "market": self._category_payload(market_rows, periods["market"], STALE_AFTER_SECONDS[periods["market"]], "market_data_indicators", symbol=symbol),
            "macro": self._category_payload(macro_rows, periods["macro"], STALE_AFTER_SECONDS[periods["macro"]], "macro_data", symbol=symbol),
            "technical": self._category_payload(technical_rows, periods["technical"], STALE_AFTER_SECONDS[periods["technical"]], "technical_indicators", symbol=symbol),
        }
        master_payload = master.model_dump() if hasattr(master, "model_dump") else master.dict()
        if master_payload.get("master_score") is None:
            master_payload.update({
                "master_score": None,
                "status": "insufficient_data",
                "reason": "master_score_missing",
            })
        else:
            master_payload.update({"status": "available", "reason": None})
        combined = _weighted_score(
            {category: payload["score"]["score"] for category, payload in categories.items()},
            master_payload.get("weights"),
        )
        for category, payload in categories.items():
            component = (daily or {}).get(category) or {}
            score = component.get("score") if periods[category] == "day" and component.get("source_status") == "fresh" else None
            payload["score"].update({
                "score": score,
                "basis": "verified_daily_indicator_evidence" if periods[category] == "day" else "period_measurements_only",
                "status": "available" if score is not None else "insufficient_data",
                "reason": None if score is not None else (
                    "no_verified_category_score" if periods[category] == "day" else "period_score_not_available"
                ),
            })
        if canonical_day:
            combined = (daily or {}).get("benchmark_score")
        watchlist_payload = await measure(
            "watchlist",
            lambda: self._build_watchlist_payload(
                user_id,
                normalized_watchlist_symbols,
                master_payload.get("weights"),
                asset_catalog=asset_catalog,
                quote_map=quote_map,
                selected_assessment=getattr(self.score_service, "last_master_assessment", None),
            ),
        )
        timings_ms["total"] = round((perf_counter() - total_started) * 1000, 2)
        if timings_ms["total"] > 500:
            logger.info(
                "Workspace snapshot latency user_id=%s symbol=%s timings_ms=%s",
                user_id,
                symbol,
                timings_ms,
            )

        return {
            "symbol": symbol,
            "asset": {
                "symbol": symbol,
                "display_name": asset_meta.get("display_name") or symbol,
                "asset_class": asset_meta.get("asset_class") or "unknown",
                "market_region": asset_meta.get("market_region") or "global",
                "timezone": asset_meta.get("timezone") or "UTC",
                "logo_url": asset_meta.get("logo_url"),
                "tradingview_symbol": asset_meta.get("tradingview_symbol"),
            },
            "periods": periods,
            "quote": quote_payload,
            "categories": categories,
            "combined": {
                "score": combined,
                "periods": periods,
                "basis": "current_benchmark" if canonical_day else "weighted_period_average",
                "weights": _normalized_weights(master_payload.get("weights")),
                "status": "available" if combined is not None else "insufficient_data",
            },
            "daily": daily,
            "master": master_payload,
            "watchlist": watchlist_payload,
            "timings_ms": timings_ms,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "ai_calls": 0,
        }

    async def _daily_scores(self, user_id: int, symbol: str) -> dict[str, Any] | None:
        try:
            payload = await self.score_service.get_daily_scores(user_id, symbol)
        except LookupError:
            return None
        return payload.model_dump() if hasattr(payload, "model_dump") else payload.dict()

    async def get_watchlist(self, user_id: int, symbols: list[str]) -> dict[str, Any]:
        user = await self.users.get_by_id(user_id)
        preferences = getattr(user, "ai_preferences", None) or {}
        weights = preferences.get("intelligence_weights", {})
        return await self._build_watchlist_payload(user_id, symbols, weights)

    async def _build_watchlist_payload(
        self,
        user_id: int,
        symbols: list[str],
        weights: dict[str, Any] | None = None,
        *,
        asset_catalog: dict[str, dict[str, Any]] | None = None,
        quote_map: dict[str, dict[str, Any]] | None = None,
        selected_assessment: tuple[int, str, dict, dict | None] | None = None,
    ) -> dict[str, Any]:
        normalized = list(dict.fromkeys(str(symbol).upper() for symbol in symbols if symbol))[:25]
        if not normalized:
            return {
                "period": "day",
                "weights": _normalized_weights(weights),
                "rows": [],
                "ai_calls": 0,
            }

        if quote_map is None:
            quote_map = await self._resolve_quote_map(normalized)
        daily_rows = await self.scores.fetch_daily_scores_batch(user_id, normalized)
        from backend.services.setup_market_match_service import SetupMarketMatchService

        match_service = SetupMarketMatchService(self.session, daily_rows=daily_rows)
        session = getattr(self, "session", None)
        if asset_catalog is None:
            asset_catalog = await AssetCatalogService(session).get_assets(normalized) if session is not None else {}
        rows = []
        for symbol in normalized:
            quote = quote_map.get(symbol)
            current_row = daily_rows.get(symbol)
            source_row = selected_assessment[3] if selected_assessment is not None else None
            assessment = (
                selected_assessment[2]
                if selected_assessment is not None
                and selected_assessment[0] == user_id
                and selected_assessment[1] == symbol
                and (
                    current_row is None and source_row is None
                    or current_row is not None and source_row is not None
                    and current_row.get("report_date") == date.today()
                    and all(
                        current_row.get(key) == source_row.get(key)
                        for key in (
                            "report_date", "calculated_at", "macro_score", "technical_score",
                            "market_score", "indicator_evidence",
                        )
                    )
                )
                else await match_service.for_asset(user_id, symbol, setups=[])
            )
            asset_meta = asset_catalog.get(symbol, {})
            combined = assessment["benchmark_score"]
            score_freshness = _freshness(
                assessment["as_of"],
                STALE_AFTER_SECONDS["day"],
                "daily_scores",
            )
            rows.append({
                "symbol": symbol,
                "display_name": asset_meta.get("display_name") or symbol,
                "asset_class": asset_meta.get("asset_class") or "unknown",
                "logo_url": asset_meta.get("logo_url"),
                "tradingview_symbol": asset_meta.get("tradingview_symbol"),
                "price": quote.get("price") if quote else None,
                "quote_currency": (quote.get("quote_currency") if quote else None)
                    or (asset_meta.get("quote_currency") if asset_meta.get("asset_class") in {"crypto", "stock", "etf", "index"} else None),
                "change_24h": quote.get("change_24h") if quote else None,
                "score": combined,
                "score_period": "day",
                "score_status": assessment["source_status"],
                "quote": _freshness(quote.get("timestamp") if quote else None, STALE_AFTER_SECONDS["quote"], "market_data"),
                "score_freshness": score_freshness,
            })
        # A saved exact pair is its own watchlist item. Never reuse a BTC base
        # score or quote for BTC/EUR or BTC/USDT.
        from backend.infrastructure.models import TradingMarket
        from backend.infrastructure.repositories.market_data_repository import MarketDataRepository
        pair_rows = []
        if callable(getattr(self.session, "execute", None)):
            pair_result = await self.session.execute(
                select(Watchlist, TradingMarket)
                .outerjoin(TradingMarket, Watchlist.market_id == TradingMarket.id)
                .where(Watchlist.user_id == user_id, Watchlist.symbol.in_(normalized))
                .order_by(Watchlist.created_at, Watchlist.id)
            )
            watchlist_entries = pair_result.all()
            pair_rows = [(item, market) for item, market in watchlist_entries if market is not None]
            legacy_symbols = {item.symbol for item, market in watchlist_entries if market is None}
        else:
            legacy_symbols = set()
        for item, market in pair_rows:
            assessment = await SetupMarketMatchService(self.session).for_asset(
                user_id, item.symbol, setups=[], market_id=market.id)
            latest = await MarketDataRepository(self.session).get_latest_exact_market_snapshot(market.id)
            if latest is not None and latest.quote_currency != market.quote_currency:
                latest = None
            rows.append({
                "symbol": item.symbol,
                "market_id": market.id,
                "display_name": asset_catalog.get(item.symbol, {}).get("display_name") or item.symbol,
                "asset_class": "crypto",
                "logo_url": asset_catalog.get(item.symbol, {}).get("logo_url"),
                "tradingview_symbol": market.tradingview_symbol,
                "price": float(latest.price) if latest and latest.price is not None else None,
                "quote_currency": market.quote_currency,
                "change_24h": float(latest.change_24h) if latest and latest.change_24h is not None else None,
                "score": assessment["benchmark_score"],
                "score_period": "day",
                "score_status": assessment["source_status"],
                "quote": _freshness(latest.source_observed_at if latest else None, STALE_AFTER_SECONDS["quote"], "exact_market_data"),
                "score_freshness": _freshness(assessment["as_of"], STALE_AFTER_SECONDS["day"], "daily_scores"),
            })
        pair_quotes = {(item.symbol, market.quote_currency) for item, market in pair_rows}
        pair_symbols = {item.symbol for item, _ in pair_rows}
        rows = [row for row in rows if _keep_watchlist_row(
            row, pair_symbols, pair_quotes, legacy_symbols)]
        return {
            "period": "day",
            "weights": _normalized_weights(weights),
            "rows": rows,
            "ai_calls": 0,
        }

    async def _fetch_user_watchlist_symbols(self, user_id: int) -> list[str]:
        stmt = select(Watchlist.symbol).where(Watchlist.user_id == user_id).order_by(Watchlist.created_at.asc(), Watchlist.id.asc())
        result = await self.session.execute(stmt)
        return [str(symbol or "").upper() for symbol in result.scalars().all() if symbol]

    async def _resolve_quote_snapshot(self, symbol: str) -> dict[str, Any]:
        quote_map = await self._resolve_quote_map([symbol])
        return quote_map.get(str(symbol or "").upper(), {})

    async def _resolve_quote_map(self, symbols: list[str]) -> dict[str, dict[str, Any]]:
        normalized = list(dict.fromkeys(str(symbol).upper() for symbol in symbols if symbol))
        if not normalized:
            return {}

        if hasattr(self.market, "get_latest_quoted_snapshots"):
            quotes = await self.market.get_latest_quoted_snapshots(normalized)
        elif hasattr(self.market, "get_latest_snapshots"):
            quotes = await self.market.get_latest_snapshots(normalized)
        else:
            quotes = []
            for symbol in normalized:
                snapshot = await self.market.get_latest_snapshot(symbol)
                if snapshot is not None:
                    quotes.append(snapshot)
        quote_map: dict[str, dict[str, Any]] = {}
        for index, row in enumerate(quotes):
            symbol = str(getattr(row, "symbol", "")).upper()
            if not symbol and len(normalized) == 1:
                symbol = normalized[0]
            elif not symbol and index < len(normalized):
                symbol = normalized[index]
            if not symbol:
                continue
            quote_map[symbol] = _materialize_quote_snapshot(row)
        return quote_map

    async def _async_empty_dict(self) -> dict[str, Any]:
        return {}

    async def get_indicator_detail(
        self,
        user_id: int,
        symbol: str,
        category: str,
        period: str,
        indicator: str,
    ) -> dict[str, Any] | None:
        symbol = str(symbol or "BTC").upper()
        category = str(category or "").lower()
        period = str(period or "day").lower()
        if category not in {"market", "macro", "technical"}:
            return None
        if period not in PERIOD_DAYS:
            period = "day"

        if category == "market":
            rows = await self._market_rows(user_id, symbol, period)
            source = "market_data_indicators"
        elif category == "macro":
            rows = await self._macro_rows(user_id, symbol, period)
            source = "macro_data"
        else:
            rows = await self._technical_rows(user_id, symbol, period)
            source = "technical_indicators"

        category_payload = self._category_payload(
            rows,
            period,
            STALE_AFTER_SECONDS[period],
            source,
            symbol=symbol,
        )
        target = _indicator_key(indicator)
        row = next(
            (item for item in category_payload["rows"] if item.get("indicator_key") == target),
            None,
        )
        if row is None:
            return None
        return {
            "symbol": symbol,
            "category": category,
            "period": period,
            "indicator": row,
            "category_score": category_payload["score"],
            "category_freshness": category_payload["freshness"],
            "ai_calls": 0,
        }

    async def _add_score_history_coverage(
        self,
        user_id: int,
        symbol: str,
        market_rows: list[dict[str, Any]],
        macro_rows: list[dict[str, Any]],
    ) -> None:
        """Expose the actual dated history used by absolute-value normalizers.

        The selected workspace period's sample_size is unrelated to the five
        distinct source days required for price, volume and absolute macro
        levels. These counts are diagnostic only and never create a score.
        """
        if not hasattr(getattr(self, "session", None), "execute"):
            return
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        market_keys = {_indicator_key(row.get("name")) for row in market_rows} & {"price", "volume"}
        if market_keys:
            day = func.date(MarketData.source_observed_at)
            stmt = select(
                func.count(func.distinct(day)).filter(MarketData.price.is_not(None)).label("price_days"),
                func.count(func.distinct(day)).filter(MarketData.volume.is_not(None)).label("volume_days"),
            ).where(
                MarketData.symbol == symbol,
                MarketData.market_id.is_(None),
                MarketData.source_observed_at >= now - timedelta(days=30),
            )
            counts = (await self.session.execute(stmt)).one()
            for row in market_rows:
                key = _indicator_key(row.get("name"))
                if key in market_keys:
                    row["score_history_coverage"] = {
                        "observed_days": int(getattr(counts, f"{key}_days") or 0),
                        "required_days": 5, "window_days": 30,
                    }
        macro_keys = {_indicator_key(row.get("name")) for row in macro_rows} & {
            "dxy", "sp500", "gold_price", "oil_price",
        }
        if macro_keys:
            macro_name = func.lower(MacroData.name)
            stmt = select(func.count(func.distinct(func.date(MacroData.source_observed_at)))).where(
                MacroData.user_id == user_id,
                MacroData.symbol == symbol,
                macro_name.in_(macro_keys),
                MacroData.source_observed_at >= now - timedelta(days=90),
                MacroData.value.is_not(None),
            ).add_columns(macro_name.label("name")).group_by(macro_name)
            counts = {row.name: int(row[0] or 0) for row in (await self.session.execute(stmt)).all()}
            for row in macro_rows:
                key = _indicator_key(row.get("name"))
                if key in macro_keys:
                    row["score_history_coverage"] = {
                        "observed_days": counts.get(key, 0),
                        "required_days": 5, "window_days": 90,
                    }

    async def _market_rows(self, user_id: int, symbol: str, period: str,
                           *, asset_class: str | None = None) -> list[dict[str, Any]]:
        allowed: set[str] = set()
        configured: list[Any] = []
        resolver = getattr(getattr(self, "market_service", None), "resolve_effective_preferences", None)
        if callable(resolver):
            resolved = await resolver(user_id, symbol=symbol, asset_class=asset_class)
            configured = list(resolved.get("rows", []))
            allowed = {
                _indicator_key(row.indicator)
                for row in configured
                if str(row.indicator or "").strip()
            }
        if period == "day":
            rows = await self.market.get_active_day_indicators(user_id, symbol)
            payload = [_market_row(row) for row in _latest_by_name(rows, "name")]
            return _include_configured_rows(
                [row for row in payload if not allowed or _indicator_key(row.get("name")) in allowed],
                configured,
            )
        else:
            rows = await self.market.get_period_indicators(user_id, symbol, PERIOD_DAYS[period])
            payload = _aggregate_by_name(rows, "name", _market_row)
            return _include_configured_rows(
                [row for row in payload if not allowed or _indicator_key(row.get("name")) in allowed],
                configured,
            )

    async def _macro_rows(self, user_id: int, symbol: str, period: str,
                          *, asset_class: str | None = None,
                          configured_override: list[Any] | None = None) -> list[dict[str, Any]]:
        allowed: set[str] = set()
        configured: list[Any] = []
        resolver = getattr(getattr(self, "macro_service", None), "resolve_effective_preferences", None)
        if configured_override is not None:
            configured = configured_override
            allowed = {_indicator_key(row.indicator) for row in configured}
        elif callable(resolver):
            resolved = await resolver(user_id, symbol=symbol, asset_class=asset_class)
            configured = list(resolved.get("rows", []))
            allowed = {
                _indicator_key(row.indicator)
                for row in configured
                if str(row.indicator or "").strip()
            }
        if period == "day":
            rows = await self.macro.get_active_day_macro_data(user_id, symbol)
            payload = [_macro_row(row) for row in _latest_by_name(rows, "name")]
            return _include_configured_rows(
                [row for row in payload if not allowed or _indicator_key(row.get("name")) in allowed],
                configured,
            )
        else:
            rows = await self.macro._get_data_by_days(user_id, PERIOD_DAYS[period], symbol=symbol)
            payload = _aggregate_by_name(rows, "name", _macro_row)
            return _include_configured_rows(
                [row for row in payload if not allowed or _indicator_key(row.get("name")) in allowed],
                configured,
            )

    async def _technical_rows(self, user_id: int, symbol: str, period: str,
                              *, asset_class: str | None = None) -> list[dict[str, Any]]:
        allowed: set[str] = set()
        configured: list[Any] = []
        resolver = getattr(getattr(self, "technical_service", None), "resolve_effective_preferences", None)
        if callable(resolver):
            resolved = await resolver(user_id, symbol=symbol, asset_class=asset_class)
            configured = list(resolved.get("rows", []))
            allowed = {
                _indicator_key(row.indicator)
                for row in configured
                if str(row.indicator or "").strip()
            }
        if period == "day":
            rows = await self.technical.get_day_data(user_id, symbol)
            payload = [_technical_row(row) for row in _latest_by_name(rows, "indicator")]
            return _include_configured_rows(
                [row for row in payload if not allowed or _indicator_key(row.get("name")) in allowed],
                configured,
            )
        elif period == "week":
            rows = await self.technical.get_week_data(user_id, symbol)
        elif period == "month":
            rows = await self.technical.get_month_data(user_id, symbol)
        else:
            rows = await self.technical.get_quarter_data(user_id, symbol)
        payload = _aggregate_by_name(rows, "indicator", _technical_row)
        return _include_configured_rows(
            [row for row in payload if not allowed or _indicator_key(row.get("name")) in allowed],
            configured,
        )

    @staticmethod
    def _category_payload(
        rows: list[dict[str, Any]],
        period: str,
        threshold: int,
        source: str,
        *, symbol: str = "BTC",
    ) -> dict[str, Any]:
        timestamps = [row.get("source_observed_at") for row in rows if row.get("source_observed_at")]
        latest_timestamp = max(timestamps) if timestamps else None
        enriched_rows = _enrich_indicator_rows(
            rows,
            period=period,
            threshold=threshold,
            source=source,
            symbol=symbol,
        )
        freshness = _freshness(
            datetime.fromisoformat(latest_timestamp) if latest_timestamp else None,
            threshold,
            source,
        )
        if period == "day":
            measured = [row for row in enriched_rows if row.get("value") is not None]
            freshness["stale"] = not measured or any(
                row["freshness"]["stale"] for row in measured
            )
        return {
            "rows": enriched_rows,
            "score": _score_summary(enriched_rows, period),
            "freshness": freshness,
        }
