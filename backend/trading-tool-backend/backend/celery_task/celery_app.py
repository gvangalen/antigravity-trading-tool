import os
import sys
import logging
from datetime import datetime, timedelta, timezone
from dotenv import load_dotenv
from celery import Celery
from celery.schedules import crontab
from celery.signals import before_task_publish, worker_process_init, worker_ready
from kombu import Queue

# =========================================================
# ⚙️ .env + sys.path
# =========================================================
dotenv_path = os.path.join(os.path.dirname(__file__), "..", ".env")
load_dotenv(dotenv_path=dotenv_path)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from backend.celery_task.queue_policy import (
    DEFAULT_QUEUE,
    NAMED_QUEUES,
    build_dispatch_schedule_entry,
    build_task_schedule_entry,
    celery_task_annotations,
    celery_task_routes,
)

# =========================================================
# 🪵 Logging
# =========================================================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

logger.info(f"🔍 CELERY_BROKER_URL = {os.getenv('CELERY_BROKER_URL')}")

# =========================================================
# 🧠 Celery instance
# =========================================================
CELERY_BROKER = os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/0")
CELERY_BACKEND = os.getenv("CELERY_RESULT_BACKEND", "redis://localhost:6379/0")

celery_app = Celery(
    "market_dashboard",
    broker=CELERY_BROKER,
    backend=CELERY_BACKEND,
)

# =========================================================
# 🕒 TIMEZONE
# =========================================================
celery_app.conf.enable_utc = False
celery_app.conf.timezone = "Europe/Amsterdam"
celery_app.conf.task_default_queue = DEFAULT_QUEUE
celery_app.conf.task_queues = tuple(Queue(queue_name) for queue_name in NAMED_QUEUES)
celery_app.conf.task_routes = celery_task_routes()

# =========================================================
# ⚡ RATE LIMITS (PER WORKLOAD/PROVIDER)
# =========================================================
celery_app.conf.task_annotations = celery_task_annotations()


@before_task_publish.connect
def stamp_task_publish_time(headers=None, **kwargs):
    """Stamp newly published tasks so deep health can report queue age."""
    if isinstance(headers, dict) and "published_at" not in headers:
        headers["published_at"] = datetime.now(timezone.utc).isoformat()


@worker_process_init.connect
def reset_sqlalchemy_pools_after_fork(**kwargs):
    """
    Celery prefork workers may inherit pooled DB connections created in the
    parent process. Clearing both sync and async pools on worker init prevents
    asyncpg futures from being bound to the wrong event loop later on.
    """
    try:
        from backend.infrastructure.database import engine, sync_engine

        try:
            engine.sync_engine.dispose()
        except Exception:
            logger.debug("Async engine pool reset skipped", exc_info=True)
        try:
            sync_engine.dispose()
        except Exception:
            logger.debug("Sync engine pool reset skipped", exc_info=True)

        logger.info("♻️ SQLAlchemy pools reset after Celery worker fork")
    except Exception:
        logger.warning("⚠️ Failed to reset SQLAlchemy pools after Celery worker fork", exc_info=True)


@worker_process_init.connect
def reset_cluster_metrics_after_fork(**kwargs):
    from backend.services.platform_metrics import reset_metrics_after_fork

    reset_metrics_after_fork()


@worker_process_init.connect
def reset_and_warm_finn_provider_after_fork(**kwargs):
    """Finish the interactive worker's network warmup before user tasks run."""
    if os.getenv("TRADAMIND_BUILD_SERVICE") != "celery-worker-finn-interactive":
        return
    try:
        from backend.utils.openai_client import (
            reset_openai_client_after_fork,
            warm_openai_structured_runtime,
        )

        if not reset_openai_client_after_fork():
            logger.warning("FINN interactive provider warmup skipped: client unavailable")
            return
        if warm_openai_structured_runtime(timeout_seconds=10):
            logger.info("FINN interactive structured provider warmed after worker fork")
        else:
            logger.warning("FINN interactive structured provider warmup did not complete")
    except Exception:
        # The worker remains available for its typed provider-failure path;
        # warmup must not hide or alter a user request's lifecycle outcome.
        logger.warning("FINN interactive provider warmup failed", exc_info=True)


@worker_ready.connect
def warm_finn_interactive_worker_after_ready(sender=None, **kwargs):
    """Warm the isolated interactive worker without involving user data or AI."""
    if os.getenv("TRADAMIND_BUILD_SERVICE") != "celery-worker-finn-interactive":
        return
    try:
        app = getattr(sender, "app", None) or celery_app
        app.send_task(
            "backend.celery_task.finn_v2_task.warm_finn_v2_interactive_worker"
        )
        logger.info("FINN interactive worker warmup queued after worker_ready")
    except Exception:
        # Readiness remains governed by the worker's broker handshake and
        # deep health; a best-effort warmup must never make it unavailable.
        logger.warning("FINN interactive worker warmup enqueue failed", exc_info=True)

# =========================================================
# 🚀 CELERY BEAT SCHEDULE (GEOPTIMALISEERD)
# =========================================================
celery_app.conf.beat_schedule = {
    "monitor_dispatch_reservations": build_task_schedule_entry(
        "backend.celery_task.dispatcher.monitor_dispatch_reservations",
        timedelta(minutes=5),
    ),
    "sync_linked_exchange_fills": build_task_schedule_entry(
        "backend.celery_task.finn_trade_review_task.sync_linked_exchange_fills",
        crontab(minute="*/5"),
    ),
    "sync_bybit_derivatives": build_task_schedule_entry(
        "backend.celery_task.finn_trade_review_task.sync_bybit_derivatives",
        crontab(minute="*/5"),
    ),
    "project_finn_trade_reviews": build_task_schedule_entry(
        "backend.celery_task.finn_trade_review_task.project_dirty_trade_reviews",
        crontab(minute="*/1"),
    ),
    "analyze_finn_trade_reviews": build_task_schedule_entry(
        "backend.celery_task.finn_trade_review_task.analyze_pending_trade_reviews",
        crontab(minute="*/1"),
    ),
    "recover_finn_trade_review_feed": build_task_schedule_entry(
        "backend.celery_task.finn_trade_review_task.recover_trade_review_feed",
        crontab(minute="*/15"),
    ),
    "finalize_finn_weekly_trade_reflections": build_task_schedule_entry(
        "backend.celery_task.finn_trade_review_task.finalize_weekly_trade_reflections",
        crontab(hour=6, minute=15),
    ),
    "reconcile_live_bot_orders": build_task_schedule_entry(
        "backend.celery_task.bot_reconciliation_task.reconcile_live_bot_orders",
        crontab(minute="*/1"),
    ),
    "recover_finn_v2_dispatches": build_task_schedule_entry(
        "backend.celery_task.finn_v2_task.recover_finn_v2_dispatches",
        timedelta(seconds=5),
    ),
    "keep_finn_v2_interactive_database_warm": build_task_schedule_entry(
        "backend.celery_task.finn_v2_task.warm_finn_v2_interactive_worker",
        timedelta(seconds=30),
    ),

    # =====================================================
    # 1️⃣ MARKET DATA (SAFE)
    # =====================================================
    "fetch_market_data": build_task_schedule_entry(
        "backend.celery_task.market_task.fetch_market_data",
        crontab(minute="*/15"),
    ),
    "refresh_portfolio_fx_rates": build_task_schedule_entry(
        "backend.celery_task.portfolio_fx_task.refresh_portfolio_fx_rates",
        crontab(minute=4),
    ),
    "sync_configured_market_snapshots": build_task_schedule_entry(
        "backend.celery_task.market_task.sync_configured_market_snapshots",
        crontab(minute="*/5"),
    ),
    "sync_exact_market_snapshots": build_task_schedule_entry(
        "backend.celery_task.market_task.sync_exact_market_snapshots",
        crontab(minute="*/5"),
    ),
    "bootstrap_indicator_histories": build_task_schedule_entry(
        "backend.celery_task.indicator_history_task.bootstrap_indicator_histories",
        crontab(minute=7),
    ),

    "fetch_market_data_7d": build_task_schedule_entry(
        "backend.celery_task.market_task.fetch_market_data_7d",
        crontab(hour=2, minute=10),
    ),

    "save_market_data_daily": build_task_schedule_entry(
        "backend.celery_task.market_task.save_market_data_daily",
        crontab(hour=2, minute=20),
    ),

    "sync_crypto_forward_returns": build_task_schedule_entry(
        "backend.celery_task.market_task.sync_crypto_forward_returns",
        crontab(hour="*/6", minute=35),
    ),

    # Owner-scoped indicator refresh is handled by
    # sync_configured_market_snapshots above. The former per-user jobs wrote
    # unscoped measurements and could race the canonical asset-scoped writer.
    # =====================================================
    # 3️⃣ RULE BASED SCORES (NO AI)
    # =====================================================
    "run_rule_based_scores": build_task_schedule_entry(
        "backend.celery_task.store_daily_scores_task.run_rule_based_daily_scores",
        crontab(minute="*/15"),
        queue_override=DEFAULT_QUEUE,
    ),
    "retry_coach_feed_copy": build_task_schedule_entry(
        "backend.celery_task.store_daily_scores_task.retry_coach_feed_copy",
        crontab(minute="*"),
    ),
    "recover_coach_feed_events": build_task_schedule_entry(
        "backend.celery_task.store_daily_scores_task.recover_coach_feed_events",
        crontab(minute="*/10"),
    ),
    "recover_daily_report_feed": build_task_schedule_entry(
        "backend.celery_task.store_daily_scores_task.recover_daily_report_feed",
        crontab(minute="*/10"),
    ),

    # =====================================================
    # 4️⃣ PORTFOLIO + SETUP + BOT (STAGGERED)
    # =====================================================
    "dispatch_portfolio_snapshots": build_dispatch_schedule_entry(
        "backend.celery_task.portfolio_snapshot_task.run_portfolio_snapshot",
        crontab(minute="*/15"),
    ),
    "dispatch_paper_position_risks": build_dispatch_schedule_entry(
        "backend.celery_task.portfolio_snapshot_task.reconcile_paper_position_risk",
        crontab(minute="5-59/15"),
    ),

    "dispatch_trading_bot": build_dispatch_schedule_entry(
        "backend.celery_task.trading_bot_task.run_daily_trading_bot",
        crontab(minute="*/15"),
    ),

    # FINN writes one report from the same owner-scoped facts used by chat and
    # Today. The independent AI insight/master-score schedules are retired.
    "dispatch_finn_daily_report": build_dispatch_schedule_entry(
        "backend.celery_task.daily_report_task.generate_daily_report",
        crontab(hour=5, minute=20),
    ),
    # Retry only today's missing owner reports. A late report must use current
    # evidence and must never be silently written under a previous date.
    "recover_missing_daily_reports": build_task_schedule_entry(
        "backend.celery_task.daily_report_task.recover_missing_daily_reports",
        crontab(hour="6-23", minute="*/10"),
        queue_override=DEFAULT_QUEUE,
    ),
    "dispatch_due_periodic_reports": build_task_schedule_entry(
        "backend.celery_task.periodic_report_schedule.dispatch_due_periodic_reports",
        crontab(minute="*/15"),
    ),
}

logger.info("🚀 Celery Beat schedule geladen (OPTIMIZED)")

# =========================================================
# 📌 PROFILED TASK IMPORTS
# =========================================================
# The API only publishes named tasks and FINN's isolated worker only consumes
# FINN tasks. Importing every market/reporting module in those processes used
# several hundred MB on the 1 GB production host before a user run began.
# The background worker retains the complete registration set. Beat and the
# API only publish named tasks, so they use the lightweight publisher profile.
CELERY_RUNTIME_PROFILE = os.getenv("TRADAMIND_CELERY_PROFILE", "full").strip().lower()
if CELERY_RUNTIME_PROFILE not in {"api", "finn", "full"}:
    raise RuntimeError("invalid_tradamind_celery_profile")

try:
    if CELERY_RUNTIME_PROFILE == "full":
        import backend.celery_task.onboarding_task
        import backend.celery_task.dispatcher
        import backend.celery_task.market_task
        import backend.celery_task.indicator_history_task
        import backend.celery_task.macro_task
        import backend.celery_task.technical_task
        import backend.celery_task.store_daily_scores_task
        import backend.celery_task.setup_task
        import backend.celery_task.regime_memory_task
        import backend.celery_task.trading_bot_task
        import backend.celery_task.bot_reconciliation_task
        import backend.celery_task.portfolio_snapshot_task
        import backend.celery_task.portfolio_fx_task
        import backend.celery_task.finn_trade_review_task
        import backend.celery_task.system_task
        import backend.celery_task.daily_report_task
        import backend.celery_task.weekly_report_task
        import backend.celery_task.monthly_report_task
        import backend.celery_task.quarterly_report_task
        import backend.celery_task.periodic_report_schedule
    if CELERY_RUNTIME_PROFILE in {"full", "finn"}:
        import backend.celery_task.finn_v2_task
    logger.info("✅ Celery tasks imported for profile=%s", CELERY_RUNTIME_PROFILE)

except Exception:
    logger.error("❌ Fout bij Celery task imports", exc_info=True)

# =========================================================
# 🚀 EXPOSE
# =========================================================
app = celery_app
