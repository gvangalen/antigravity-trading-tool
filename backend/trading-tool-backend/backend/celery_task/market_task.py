import asyncio
import logging
import requests
import json
import time
from datetime import datetime, time as clock_time, timezone
from collections import defaultdict
from zoneinfo import ZoneInfo

from celery import shared_task
from tenacity import retry, stop_after_attempt, wait_exponential

from backend.utils.db import get_db_connection
from backend.celery_task.btc_price_history_task import update_btc_history
from backend.utils.scoring_utils import generate_scores_db
from backend.infrastructure.database import async_session_factory, run_celery_coroutine
from backend.infrastructure.models import UserIndicatorConfig, Watchlist
from backend.services.macro_data_service import MacroDataService
from backend.services.asset_catalog_service import AssetCatalogService
from backend.services.market_data_ingestion_service import MarketDataIngestionService
from backend.services.market_data_service import MarketDataService
from backend.services.technical_data_service import TechnicalDataService
from sqlalchemy import select, text

# =====================================================
# ⚙️ Config
# =====================================================
TIMEOUT = 10
HEADERS = {"Content-Type": "application/json"}
SYMBOL = "BTC"
# A free/provider-limited account must not be exhausted by one periodic sweep.
# A deterministic round-robin picks up every remaining scope without holding
# the market queue hostage.
MAX_CONFIGURED_INDICATOR_SCOPES_PER_RUN = 4

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)


def _configured_scope_window(scopes: list[tuple[int, str, str]], *, window_index: int) -> list[tuple[int, str, str]]:
    """Select one bounded round-robin window without persisting user state."""
    ordered = sorted(scopes)
    if len(ordered) <= MAX_CONFIGURED_INDICATOR_SCOPES_PER_RUN:
        return ordered
    start = (window_index * MAX_CONFIGURED_INDICATOR_SCOPES_PER_RUN) % len(ordered)
    return [
        ordered[(start + offset) % len(ordered)]
        for offset in range(MAX_CONFIGURED_INDICATOR_SCOPES_PER_RUN)
    ]


def _scheduled_quote_due(asset: dict | None, *, now: datetime) -> bool:
    """Avoid spending stock/ETF quote credits outside US regular trading hours.

    This only controls the periodic refresh. An explicit user read may still
    request the provider; Paper execution continues to require a recent quote.
    Exchange holidays remain a provider/source concern, not an open signal.
    """
    if not asset or str(asset.get("asset_class") or "").lower() not in {"stock", "etf"}:
        return True
    if str(asset.get("market_region") or "").lower() != "us":
        return True
    if str(asset.get("timezone") or "") not in {"America/New_York", "US/Eastern"}:
        return True
    local = now.astimezone(ZoneInfo("America/New_York"))
    return local.weekday() < 5 and clock_time(9, 30) <= local.time() < clock_time(16, 5)


async def _due_scheduled_symbols(session, symbols: list[str], *, now: datetime) -> list[str]:
    assets = await AssetCatalogService(session).get_assets(symbols)
    return [symbol for symbol in symbols
            if _scheduled_quote_due(assets.get(symbol), now=now)]


async def _sync_configured_market_snapshots() -> dict:
    """Refresh quotes and materialize every owner-scoped enabled indicator.

    A configured indicator is a durable user choice.  When a provider was
    temporarily unavailable at creation time, its configuration remains valid
    but the workspace has no measured row yet.  This task rehydrates those
    rows through the existing category services after snapshots are refreshed;
    it does not create a second indicator contract or mutate preferences.
    """
    async with async_session_factory() as session:
        watchlist_symbols = (await session.execute(select(Watchlist.symbol).distinct())).scalars().all()
        configured_rows = (
            await session.execute(
                select(UserIndicatorConfig).where(
                    UserIndicatorConfig.enabled.is_(True),
                    UserIndicatorConfig.symbol.is_not(None),
                    UserIndicatorConfig.market_id.is_(None),
                    text("NOT EXISTS (SELECT 1 FROM users u WHERE u.id=user_indicator_configs.user_id "
                         "AND u.ai_preferences->>'qa_fixture'='manual_trade_temporary_v1')"),
                )
            )
        ).scalars().all()
        scope_revisions = {}
        for row in configured_rows:
            symbol = str(row.symbol or "").strip().upper()
            category = str(row.category or "").strip().lower()
            if not symbol or category not in {"market", "macro", "technical"}:
                continue
            scope = (int(row.user_id), symbol, category)
            updated_at = getattr(row, "updated_at", None) or getattr(row, "created_at", None)
            if scope not in scope_revisions or updated_at > scope_revisions[scope]:
                scope_revisions[scope] = updated_at
        candidate_symbols = list(
            dict.fromkeys(
                str(symbol or "").strip().upper()
                for symbol in [*watchlist_symbols, *(scope[1] for scope in scope_revisions)]
                if str(symbol or "").strip()
            )
        )
        due_set = set(await _due_scheduled_symbols(
            session, candidate_symbols, now=datetime.now(timezone.utc),
        ))
        # Choose the limited configured work from symbols due for a refresh,
        # so closed-session stocks do not occupy every slot for crypto users.
        due_scopes = [scope for scope in scope_revisions if scope[1] in due_set]
        configured_scopes = _configured_scope_window(
            due_scopes, window_index=int(time.time() // 300),
        )
        deferred_scope_count = max(0, len(due_scopes) - len(configured_scopes))
        symbols = list(dict.fromkeys(
            str(symbol or "").strip().upper()
            for symbol in [*watchlist_symbols, *(scope[1] for scope in configured_scopes)]
            if str(symbol or "").strip()
        ))
        due_symbols = [symbol for symbol in symbols if symbol in due_set]
        closed_session_count = len(candidate_symbols) - len(due_set)
        if not due_symbols:
            return {
                "requested": [],
                "ingested": [],
                "failed": [],
                "success_count": 0,
                "failure_count": 0,
                "rehydrated_scopes": [],
                "rehydration_failures": [],
                "deferred_scope_count": deferred_scope_count,
                "deferred_closed_session_symbols": closed_session_count,
            }

        # The configuration read must not keep a transaction open while
        # providers fetch quotes. All values needed below are plain scalars.
        await session.rollback()
        result = await MarketDataIngestionService(session).ingest_latest_snapshots(
            due_symbols,
            commit=True,
            continue_on_error=True,
            release_catalog_read_transaction=True,
        )
        services = {
            "market": MarketDataService(session),
            "macro": MacroDataService(session),
            "technical": TechnicalDataService(session),
        }
        rehydrated_scopes = []
        rehydration_failures = []
        for user_id, symbol, category in sorted(configured_scopes):
            try:
                materialization = await services[category].sync_effective_indicators(user_id, symbol)
                if materialization.get("failed"):
                    # Individual provider failures may coexist with valid
                    # writes from other indicators in this scope.
                    if materialization.get("synced"):
                        await session.commit()
                    else:
                        await session.rollback()
                    rehydration_failures.append({"user_id": user_id, "symbol": symbol, "category": category})
                    continue
                await session.commit()
                rehydrated_scopes.append({"user_id": user_id, "symbol": symbol, "category": category})
            except Exception:
                await session.rollback()
                # A single unavailable upstream indicator must not starve other
                # user workspaces or make the snapshot task fail as a whole.
                logger.exception("Configured %s indicator refresh failed for %s", category, symbol)
                rehydration_failures.append({"user_id": user_id, "symbol": symbol, "category": category})
        result["rehydrated_scopes"] = rehydrated_scopes
        result["rehydration_failures"] = rehydration_failures
        result["deferred_scope_count"] = deferred_scope_count
        result["deferred_closed_session_symbols"] = closed_session_count
        return result


async def _sync_exact_market_snapshots(market_id: int | None = None) -> dict:
    """Refresh verified spot pairs selected in Analyse or referenced by plans.

    The legacy symbol-wide job cannot supply a pair quote. Each provider read
    is bound to the persisted venue symbol and writes its own market ID.
    Pair-bound bots remain held until the score and execution consumers use
    this same identity end to end.
    """
    from backend.services.indicator_history_bootstrap import IndicatorHistoryBootstrap
    from backend.services.exact_market_indicator_service import ExactMarketIndicatorService
    from backend.services.pair_indicator_config_service import PairIndicatorConfigService, effective_pair_configs
    from backend.services.trading_market_service import TradingMarket
    from backend.celery_task.store_daily_scores_task import (
        build_daily_scores_for_market, reconcile_coach_feed_score,
    )

    async with async_session_factory() as session:
        result = await session.execute(text("""
            SELECT DISTINCT tm.id, tm.asset_symbol, tm.quote_currency, tm.venue,
                   tm.provider, tm.provider_symbol, tm.tradingview_symbol,
                   tm.source_verified_at
            FROM trading_markets tm
            WHERE tm.is_active = TRUE
              AND (CAST(:market_id AS INTEGER) IS NULL OR tm.id = CAST(:market_id AS INTEGER))
              AND (EXISTS (SELECT 1 FROM user_indicator_configs c
                           JOIN users u ON u.id=c.user_id
                           WHERE c.market_id = tm.id
                             AND COALESCE(u.ai_preferences->>'qa_fixture','')
                                 <> 'manual_trade_temporary_v1')
                   OR EXISTS (SELECT 1 FROM watchlists w
                              JOIN users u ON u.id=w.user_id
                              WHERE w.market_id = tm.id
                                AND COALESCE(u.ai_preferences->>'qa_fixture','')
                                    <> 'manual_trade_temporary_v1')
                   OR EXISTS (SELECT 1 FROM setups s
                              JOIN users u ON u.id=s.user_id
                              WHERE s.market_id = tm.id
                                AND COALESCE(u.ai_preferences->>'qa_fixture','')
                                    <> 'manual_trade_temporary_v1')
                   OR EXISTS (SELECT 1 FROM watchlists w
                              JOIN asset_catalog a ON a.symbol = tm.asset_symbol
                              JOIN users u ON u.id=w.user_id
                              WHERE w.symbol = tm.asset_symbol AND w.market_id IS NULL
                                AND a.quote_currency = tm.quote_currency
                                AND COALESCE(u.ai_preferences->>'qa_fixture','')
                                    <> 'manual_trade_temporary_v1'))
            ORDER BY tm.id, tm.asset_symbol, tm.quote_currency, tm.venue,
                     tm.provider, tm.provider_symbol, tm.tradingview_symbol,
                     tm.source_verified_at
        """), {"market_id": market_id})
        markets = [TradingMarket(**row) for row in result.mappings().all()]
        if not markets:
            return {"scopes": [], "deferred_scope_count": 0}
        if market_id is None:
            window = _configured_scope_window(
                [(market.id, market.asset_symbol, market.quote_currency) for market in markets],
                window_index=int(time.time() // 300),
            )
            selected_ids = {scope[0] for scope in window}
        else:
            selected_ids = {market_id}
        await session.rollback()
        outcomes = []
        refreshed_macro = set()
        for market in markets:
            if market.id not in selected_ids:
                continue
            try:
                snapshot = await MarketDataIngestionService(session).ingest_exact_market_snapshot(market)
                try:
                    history = await IndicatorHistoryBootstrap(session).bootstrap_exact_market(
                        market, required_days=220)
                except Exception as history_exc:
                    await session.rollback()
                    logger.warning("Exact market history pending: market_id=%s code=%s",
                                   market.id, type(history_exc).__name__)
                    history = {"status": "source_unavailable", "observed_days": 0}
                indicator_service = ExactMarketIndicatorService(session)
                live_rsi_reading = None
                if str(market.provider or "").lower() == "binance":
                    # The venue read is deliberately outside the pair write lock
                    # and any open database transaction. Owner-only repair and
                    # synchronous configuration APIs never call the provider.
                    await session.rollback()
                    try:
                        live_rsi_reading = await indicator_service._live_rsi_reading(market)
                    except Exception as rsi_exc:
                        logger.warning("Exact market RSI pending: market_id=%s code=%s",
                                       market.id, type(rsi_exc).__name__)
                indicators = await indicator_service.materialize(
                    market, live_rsi_reading=live_rsi_reading)
                score_outcomes = []
                for user_id in indicators["owners"]:
                    pair_configs = effective_pair_configs(
                        await PairIndicatorConfigService(session).rows(user_id, market))
                    macro_names = [name for (owner, category, name) in pair_configs
                                   if owner == user_id and category == "macro"
                                   and (user_id, market.asset_symbol, name) not in refreshed_macro]
                    if macro_names:
                        refreshed_macro.update((user_id, market.asset_symbol, name)
                                               for name in macro_names)
                        macro_result = await MacroDataService(session).sync_effective_indicators(
                            user_id, market.asset_symbol,
                            indicator_names_override=macro_names)
                        if macro_result.get("failed"):
                            logger.warning("Pair macro refresh pending: market_id=%s user_id=%s",
                                           market.id, user_id)
                        await session.commit()
                    try:
                        score_outcomes.append(await asyncio.to_thread(
                            build_daily_scores_for_market, user_id, market.id))
                    except Exception as score_exc:
                        logger.warning("Exact market score pending: market_id=%s user_id=%s code=%s",
                                       market.id, user_id, type(score_exc).__name__)
                        # The quote is already committed. Let FINN review a
                        # measured move even when its benchmark is unavailable;
                        # a successful score build dispatches this itself.
                        try:
                            reconcile_coach_feed_score.delay(
                                user_id, market.asset_symbol, market.id)
                        except Exception:
                            logger.warning("FINN pair plan-check dispatch pending: market_id=%s user_id=%s",
                                           market.id, user_id, exc_info=True)
                outcomes.append({"market_id": market.id, "status": "ready",
                                 "observed_at": snapshot.get("observed_at"),
                                 "history_status": history["status"],
                                 "observed_days": history["observed_days"],
                                 "indicator_count": indicators["written"],
                                 "score_count": len(score_outcomes)})
            except Exception as exc:
                await session.rollback()
                logger.warning("Exact market refresh pending: market_id=%s code=%s",
                               market.id, type(exc).__name__)
                outcomes.append({"market_id": market.id, "status": "source_unavailable",
                                 "error_code": type(exc).__name__})
        return {"scopes": outcomes,
                "deferred_scope_count": len(markets) - len(selected_ids)}


@shared_task(name="backend.celery_task.market_task.sync_exact_market_snapshots")
def sync_exact_market_snapshots(market_id: int | None = None):
    return run_celery_coroutine(_sync_exact_market_snapshots(market_id=market_id))


async def _repair_exact_market_owner_scores(user_id: int, market_id: int) -> dict:
    """Rebuild one owner's pair evidence from stored sources, without provider calls."""
    from backend.services.exact_market_indicator_service import ExactMarketIndicatorService
    from backend.services.trading_market_service import TradingMarket
    from backend.celery_task.store_daily_scores_task import build_daily_scores_for_market

    if type(user_id) is not int or user_id <= 0 or type(market_id) is not int or market_id <= 0:
        return {"status": "invalid_scope"}
    async with async_session_factory() as session:
        result = await session.execute(text("""
            SELECT tm.id, tm.asset_symbol, tm.quote_currency, tm.venue,
                   tm.provider, tm.provider_symbol, tm.tradingview_symbol,
                   tm.source_verified_at
            FROM trading_markets tm
            WHERE tm.id = :market_id AND tm.is_active = TRUE
              AND (EXISTS (SELECT 1 FROM watchlists w
                           WHERE w.user_id = :user_id AND w.market_id = tm.id)
                   OR EXISTS (SELECT 1 FROM watchlists w
                              JOIN asset_catalog a ON a.symbol = tm.asset_symbol
                              WHERE w.user_id = :user_id AND w.symbol = tm.asset_symbol
                                AND w.market_id IS NULL AND a.quote_currency = tm.quote_currency)
                   OR EXISTS (SELECT 1 FROM setups s
                              WHERE s.user_id = :user_id AND s.market_id = tm.id)
                   OR EXISTS (SELECT 1 FROM user_indicator_configs c
                              WHERE c.user_id = :user_id AND c.market_id = tm.id))
        """), {"user_id": user_id, "market_id": market_id})
        row = result.mappings().first()
        if row is None:
            return {"status": "owner_market_not_tracked"}
        market = TradingMarket(**row)
        materialized = await ExactMarketIndicatorService(session).materialize(
            market, owner_ids={user_id}, only_owner=True)
        await session.rollback()
    scored = await asyncio.to_thread(build_daily_scores_for_market, user_id, market_id)
    scores = scored["scores"]
    status = ("complete" if all(scores.get(category) is not None
                                for category in ("market", "macro", "technical"))
              else "incomplete")
    return {"status": status, "market_id": market_id, "user_id": user_id,
            "indicator_count": materialized["written"], "scores": scores}


@shared_task(name="backend.celery_task.market_task.repair_exact_market_owner_scores")
def repair_exact_market_owner_scores(user_id: int, market_id: int):
    return run_celery_coroutine(_repair_exact_market_owner_scores(
        user_id=user_id, market_id=market_id))

# =====================================================
# 🔁 Safe HTTP-get met retry
# =====================================================
@retry(stop=stop_after_attempt(3), wait=wait_exponential(min=5, max=20), reraise=True)
def safe_get(url, params=None):
    resp = requests.get(url, headers=HEADERS, params=params, timeout=TIMEOUT)
    resp.raise_for_status()
    return resp.json()

# =====================================================
# 🔍 Market RAW endpoints (DB-gedreven, GLOBAAL)
# =====================================================
def load_market_raw_endpoints():
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT name, link
                FROM indicators
                WHERE category = 'market_raw'
                  AND active = TRUE
            """)
            return {r[0]: r[1] for r in cur.fetchall()}
    finally:
        conn.close()

# =====================================================
# 🌐 RAW market data ophalen (GLOBAAL)
# =====================================================
def fetch_raw_market_data():
    endpoints = load_market_raw_endpoints()

    change_url = endpoints.get(
        "btc_change_24h",
        "https://api.coingecko.com/api/v3/simple/price"
        "?ids=bitcoin&vs_currencies=usd&include_24hr_change=true"
    )

    volume_url = endpoints.get(
        "btc_volume",
        "https://api.coingecko.com/api/v3/coins/bitcoin/market_chart"
    )

    r = safe_get(change_url)
    price = float(r["bitcoin"]["usd"])
    change_24h = float(r["bitcoin"]["usd_24h_change"])

    r2 = safe_get(volume_url, params={"vs_currency": "usd", "days": "1"})
    volume = float(r2["total_volumes"][-1][1]) if r2.get("total_volumes") else None

    return {
        "price": price,
        "volume": volume,
        "change_24h": change_24h,
    }

# =====================================================
# 💾 Opslaan market_data (GLOBAAL)
# =====================================================
def store_market_data_db(symbol, price, volume, change_24h):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO market_data
                    (symbol, price, volume, change_24h, timestamp)
                VALUES (%s, %s, %s, %s, %s)
            """, (
                symbol,
                price,
                volume,
                change_24h,
                datetime.utcnow()
            ))
        conn.commit()
        logger.info("💾 market_data opgeslagen (globaal).")
    except Exception:
        conn.rollback()
        logger.error("❌ Fout bij opslaan market_data", exc_info=True)
    finally:
        conn.close()

# =====================================================
# 🔁 RAW → DB helper
# =====================================================
def process_market_now():
    raw = fetch_raw_market_data()
    if not raw:
        logger.warning("⚠️ Geen RAW market data ontvangen.")
        return
    store_market_data_db(
        SYMBOL,
        raw["price"],
        raw["volume"],
        raw["change_24h"]
    )

# =====================================================
# 🚀 Celery — live market update (GLOBAAL)
# =====================================================
@shared_task(name="backend.celery_task.market_task.fetch_market_data")
def fetch_market_data():
    logger.info("📈 Start live market RAW fetch...")
    try:
        process_market_now()
        logger.info("✅ Live market RAW data verwerkt.")
    except Exception:
        logger.error("❌ Fout in fetch_market_data", exc_info=True)


@shared_task(name="backend.celery_task.market_task.sync_configured_market_snapshots")
def sync_configured_market_snapshots():
    """Persist fresh quotes for configured watchlist assets without blocking FINN."""
    try:
        result = run_celery_coroutine(_sync_configured_market_snapshots())
        # Score 2.0 verifies that the saved score used these exact source
        # measurements. Rebuild after the indicator transaction commits;
        # otherwise a fresh quote can make the previous score unavailable
        # until the separate fifteen-minute scoring schedule catches up.
        from backend.celery_task.store_daily_scores_task import store_daily_scores_task

        queued_users = []
        queue_failures = []
        for user_id in sorted({scope["user_id"] for scope in result.get("rehydrated_scopes", [])}):
            try:
                store_daily_scores_task.apply_async(args=(user_id,))
                queued_users.append(user_id)
            except Exception:
                logger.exception("Cannot enqueue Score 2.0 rebuild for user_id=%s", user_id)
                queue_failures.append(user_id)
        result["score_rebuild_queued_users"] = queued_users
        result["score_rebuild_queue_failures"] = queue_failures
        logger.info(
            "Configured market snapshot refresh completed: %s ingested, %s pending.",
            result["success_count"],
            result["failure_count"],
        )
        return result
    except Exception:
        # A provider outage is reported by the typed availability path.  It
        # must not make the market worker or unrelated FINN work unavailable.
        logger.exception("Configured market snapshot refresh failed")
        return {"requested": [], "ingested": [], "failed": [{"error": "refresh_failed"}], "success_count": 0, "failure_count": 1}


async def _materialize_asset_benchmark(user_id: int, symbol: str):
    outcomes = {}
    async with async_session_factory() as session:
        services = {"market": MarketDataService(session), "macro": MacroDataService(session),
                    "technical": TechnicalDataService(session)}
        for category, service in services.items():
            try:
                result = await service.sync_effective_indicators(user_id, symbol)
                if result.get("synced"):
                    await session.commit()
                else:
                    await session.rollback()
                outcomes[category] = "partial" if result.get("failed") else "complete"
            except Exception:
                await session.rollback()
                logger.exception("Copied %s benchmark source refresh failed for %s", category, symbol)
                outcomes[category] = "pending_source"
    return outcomes


@shared_task(name="backend.celery_task.market_task.materialize_asset_benchmark",
             autoretry_for=(Exception,), retry_backoff=True, retry_jitter=True,
             retry_kwargs={"max_retries": 2})
def materialize_asset_benchmark(user_id: int, symbol: str):
    normalized_symbol = str(symbol or "").strip().upper()
    if type(user_id) is not int or user_id <= 0 or not normalized_symbol:
        return {"status": "invalid_scope"}
    outcomes = run_celery_coroutine(_materialize_asset_benchmark(user_id, normalized_symbol))
    from backend.celery_task.store_daily_scores_task import store_daily_scores_task
    store_daily_scores_task.apply_async(kwargs={"user_id": user_id, "symbol": normalized_symbol})
    return {"status": "score_refresh_queued", "symbol": normalized_symbol,
            "source_status": outcomes}

# =====================================================
# 🕛 Dagelijkse snapshot (GLOBAAL)
# =====================================================
@shared_task(name="backend.celery_task.market_task.save_market_data_daily")
def save_market_data_daily():
    logger.info("🕛 Dagelijkse market snapshot gestart...")
    try:
        process_market_now()
        update_btc_history()
        logger.info("✅ Dagelijkse market snapshot voltooid.")
    except Exception:
        logger.error("❌ Fout in save_market_data_daily", exc_info=True)

# =====================================================
# 📆 7-daagse OHLC + volume (GLOBAAL)
# =====================================================
@shared_task(name="backend.celery_task.market_task.fetch_market_data_7d")
def fetch_market_data_7d():
    """
    Bouwt een consistente 7-daagse market view:
    - 6 gesloten dagen (Binance 1D candles)
    - + vandaag (partial) uit market_data
    """
    logger.info("📆 Start fetch_market_data_7d (fixed logic)...")
    conn = get_db_connection()

    try:
        # =====================================================
        # 1️⃣ Binance: LAATSTE 6 GESLOTEN DAGEN
        # =====================================================
        binance_url = "https://api.binance.com/api/v3/klines"
        candles = safe_get(binance_url, params={
            "symbol": "BTCUSDT",
            "interval": "1d",
            "limit": 6
        })

        historical = []
        for c in candles:
            date = datetime.utcfromtimestamp(int(c[0]) / 1000).date()
            open_p, high_p, low_p, close_p = map(float, c[1:5])
            change = round(((close_p - open_p) / open_p) * 100, 2)

            historical.append({
                "date": date,
                "open": open_p,
                "high": high_p,
                "low": low_p,
                "close": close_p,
                "change": change,
            })

        # =====================================================
        # 2️⃣ VANDAAG (PARTIAL) UIT market_data
        # =====================================================
        with conn.cursor() as cur:
            cur.execute("""
                SELECT price, volume, change_24h, timestamp
                FROM market_data
                WHERE market_id IS NULL
                ORDER BY timestamp DESC
                LIMIT 1
            """)
            row = cur.fetchone()

        if not row:
            logger.warning("⚠️ Geen live market_data gevonden — sla vandaag over")
            today_row = None
        else:
            price, volume, change_24h, ts = row
            today_date = ts.date()

            today_row = {
                "date": today_date,
                "open": price,
                "high": price,
                "low": price,
                "close": price,
                "change": float(change_24h),
                "volume": float(volume) if volume else 0.0,
            }

        # =====================================================
        # 3️⃣ VOLUME CONTEXT (7D) — CoinGecko
        # =====================================================
        vol_data = safe_get(
            "https://api.coingecko.com/api/v3/coins/bitcoin/market_chart",
            params={"vs_currency": "usd", "days": "7"}
        )

        volume_by_date = defaultdict(list)
        for ts, vol in vol_data.get("total_volumes", []):
            d = datetime.utcfromtimestamp(ts / 1000).date()
            volume_by_date[d].append(vol)

        avg_volume = {
            d: sum(v) / len(v)
            for d, v in volume_by_date.items()
        }

        # =====================================================
        # 4️⃣ OPSLAAN HISTORIE
        # =====================================================
        with conn.cursor() as cur:
            for d in historical:
                cur.execute("""
                    INSERT INTO market_data_7d
                        (symbol, date, open, high, low, close, change, volume, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW())
                    ON CONFLICT (symbol, date)
                    DO UPDATE SET
                        open = EXCLUDED.open,
                        high = EXCLUDED.high,
                        low = EXCLUDED.low,
                        close = EXCLUDED.close,
                        change = EXCLUDED.change,
                        volume = EXCLUDED.volume,
                        created_at = NOW();
                """, (
                    SYMBOL,
                    d["date"],
                    d["open"],
                    d["high"],
                    d["low"],
                    d["close"],
                    d["change"],
                    float(avg_volume.get(d["date"], 0)),
                ))

        # =====================================================
        # 5️⃣ OPSLAAN VANDAAG (PARTIAL)
        # =====================================================
        if today_row:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO market_data_7d
                        (symbol, date, open, high, low, close, change, volume, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW())
                    ON CONFLICT (symbol, date)
                    DO UPDATE SET
                        open = EXCLUDED.open,
                        high = EXCLUDED.high,
                        low = EXCLUDED.low,
                        close = EXCLUDED.close,
                        change = EXCLUDED.change,
                        volume = EXCLUDED.volume,
                        created_at = NOW();
                """, (
                    SYMBOL,
                    today_row["date"],
                    today_row["open"],
                    today_row["high"],
                    today_row["low"],
                    today_row["close"],
                    today_row["change"],
                    today_row["volume"],
                ))

        conn.commit()
        logger.info("✅ market_data_7d correct opgebouwd (incl. vandaag).")

    except Exception:
        logger.exception("❌ Fout in fetch_market_data_7d")
        conn.rollback()
    finally:
        conn.close()


@shared_task(name="backend.celery_task.market_task.sync_crypto_forward_returns")
def sync_crypto_forward_returns():
    """Houd ondersteunde crypto forward returns warm, zodat de workspace snel blijft."""

    async def _run():
        async with async_session_factory() as session:
            service = MarketDataService(session)
            return await service.sync_supported_forward_returns(asset_class="crypto")

    try:
        logger.info("📚 Start crypto forward returns sync...")
        result = run_celery_coroutine(_run())
        logger.info("✅ Crypto forward returns sync voltooid: %s", result)
    except Exception:
        logger.exception("❌ Crypto forward returns sync mislukt")

# =====================================================
# 📈 Forward returns (GLOBAAL)
# =====================================================
@shared_task(name="backend.celery_task.market_task.calculate_and_save_forward_returns")
def calculate_and_save_forward_returns():
    logger.info("📈 Forward returns berekenen...")
    conn = get_db_connection()

    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT date, price
                FROM btc_price_history
                ORDER BY date ASC
            """)
            rows = cur.fetchall()

        if not rows:
            return

        data = [{"date": r[0], "price": float(r[1])} for r in rows]
        periods = [7, 30, 90]

        with conn.cursor() as cur:
            for i, start in enumerate(data):
                for days in periods:
                    j = i + days
                    if j >= len(data):
                        continue

                    end = data[j]
                    change = ((end["price"] - start["price"]) / start["price"]) * 100
                    avg_daily = change / days

                    cur.execute("""
                        INSERT INTO market_forward_returns
                            (symbol, period, start_date, end_date, change, avg_daily)
                        VALUES (%s, %s, %s, %s, %s, %s)
                        ON CONFLICT (symbol, period, start_date)
                        DO UPDATE SET
                            end_date = EXCLUDED.end_date,
                            change = EXCLUDED.change,
                            avg_daily = EXCLUDED.avg_daily;
                    """, (
                        SYMBOL,
                        f"{days}d",
                        start["date"],
                        end["date"],
                        round(change, 2),
                        round(avg_daily, 3)
                    ))

        conn.commit()
        logger.info("✅ Forward returns opgeslagen.")
    except Exception:
        logger.error("❌ Fout in calculate_and_save_forward_returns", exc_info=True)
    finally:
        conn.close()

# =====================================================
# 📊 USER-AWARE MARKET INDICATORS (PRO DEBUG + MAPPING)
# =====================================================
def fetch_and_process_market_indicators(user_id: int):

    logger.info("========================================")
    logger.info(f"📊 START market indicators ingestie (user_id={user_id})")

    conn = get_db_connection()

    if not conn:
        logger.error("❌ Geen DB-verbinding (market indicators)")
        return

    try:

        # =====================================================
        # 1️⃣ Actieve market-indicators ophalen
        # =====================================================
        with conn.cursor() as cur:
            cur.execute("""
                SELECT name
                FROM indicators
                WHERE category = 'market'
                  AND active = TRUE
                ORDER BY name
            """)
            indicators = [r[0] for r in cur.fetchall()]

        if not indicators:
            logger.warning("⚠️ Geen actieve market indicators")
            return

        # =====================================================
        # 2️⃣ Volume context berekenen
        # =====================================================
        with conn.cursor() as cur:
            cur.execute("""
                SELECT volume
                FROM market_data
                WHERE volume IS NOT NULL AND market_id IS NULL
                ORDER BY timestamp DESC
                LIMIT 8
            """)
            volumes = [r[0] for r in cur.fetchall() if r[0] and r[0] > 0]

        if len(volumes) < 2:
            logger.warning("⚠️ Onvoldoende volume data")
            return

        volume_today = volumes[0]
        avg_volume = sum(volumes[1:]) / len(volumes[1:])

        volume_change_pct = (
            round(((volume_today - avg_volume) / avg_volume) * 100, 2)
            if avg_volume > 0 else None
        )

        # =====================================================
        # 3️⃣ Laatste prijs + change_24h
        # =====================================================
        with conn.cursor() as cur:
            cur.execute("""
                SELECT price, change_24h, source_observed_at
                FROM market_data
                WHERE market_id IS NULL
                ORDER BY timestamp DESC
                LIMIT 1
            """)
            row = cur.fetchone()

        if not row:
            logger.warning("⚠️ Geen market_data snapshot")
            return

        price_now, change_24h, source_timestamp = row

        indicator_value_map = {
            "change_24h": float(change_24h),
            "volume": volume_change_pct,
        }

        # =====================================================
        # 4️⃣ RAW indicator-waarden opslaan
        # =====================================================
        inserted = 0

        with conn.cursor() as cur:

            for name in indicators:

                value = indicator_value_map.get(name)

                if value is None:
                    continue

                cur.execute("""
                    INSERT INTO market_data_indicators
                        (user_id, name, value, timestamp, source_observed_at)
                    VALUES (%s, %s, %s, %s, %s)
                """, (
                    user_id,
                    name,
                    value,
                    datetime.utcnow(),
                    source_timestamp,
                ))

                inserted += 1

        conn.commit()

        logger.info(f"✅ Market indicator ingestie klaar | indicators={inserted}")

        # =====================================================
        # 5️⃣ CENTRALE MARKET SCORING (1x berekenen)
        # =====================================================
        market_scores = generate_scores_db(
            category="market",
            user_id=user_id
        )

        scores = market_scores.get("scores", {})

        # =====================================================
        # 6️⃣ ENRICHMENT → score / trend / uitleg / actie
        # =====================================================
        with conn.cursor() as cur:

            for name, obj in scores.items():

                cur.execute("""
                    UPDATE market_data_indicators
                    SET
                        score = %s,
                        trend = %s,
                        interpretation = %s,
                        action = %s
                    WHERE user_id = %s
                      AND name = %s
                      AND DATE(timestamp) = CURRENT_DATE
                """, (
                    obj["score"],
                    obj["trend"],
                    obj["interpretation"],
                    obj["action"],
                    user_id,
                    name,
                ))

        # =====================================================
        # 7️⃣ Opslaan market_score + top contributors
        # =====================================================
        market_score = market_scores.get("total_score", 10)
        top_contributors = market_scores.get("top_contributors", [])

        with conn.cursor() as cur:

            cur.execute("""
                UPDATE daily_scores
                SET
                    market_score = %s,
                    market_top_contributors = %s::jsonb
                WHERE user_id = %s
                  AND report_date = CURRENT_DATE
            """, (
                market_score,
                json.dumps(top_contributors),
                user_id
            ))

        conn.commit()

        logger.info(f"📊 Market score opgeslagen: {market_score}")
        logger.info(f"⭐ Market top contributors: {top_contributors}")
        logger.info("========================================")

    except Exception:

        conn.rollback()
        logger.exception("❌ Fout in market indicator ingestie")

    finally:
        conn.close()
        
# =====================================================
# 🚀 Celery wrapper (via dispatcher)
# =====================================================
@shared_task(name="backend.celery_task.market_task.fetch_market_indicators")
def fetch_market_indicators(user_id: int):
    """
    ✔ Haalt market indicators op
    ✔ Slaat waarden op in market_data_indicators
    ✔ Berekent market_score centraal via generate_scores_db
    ✔ Slaat market_score + top contributors op in daily_scores
    ✔ Start geen AI; de nachtelijke Market AI-taak verwerkt de opgeslagen data
    """
    if user_id is None:
        raise ValueError("❌ user_id verplicht")

    logger.info("========================================")
    logger.info(f"📊 START market pipeline (user_id={user_id})")
    logger.info("========================================")

    # 1️⃣ Indicators + market_score/top contributors
    fetch_and_process_market_indicators(user_id)

    logger.info(f"🏁 EINDE market pipeline (user_id={user_id})")
    logger.info("========================================")
