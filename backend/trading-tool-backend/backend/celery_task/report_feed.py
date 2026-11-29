"""Publish one coach-feed item after a periodic report is committed."""

import logging
from datetime import date, datetime, timezone

logger = logging.getLogger(__name__)


def publish_periodic_report_ready(user_id: int, report_type: str, report_date: date,
                                  report: dict | None = None) -> None:
    if report_type not in {"weekly", "monthly", "quarterly"}:
        raise ValueError("Unsupported report type")

    from backend.infrastructure.database import run_celery_isolated_session
    from backend.services.finn_coach_feed_service import FinnCoachFeedService
    from backend.services.finn_report_attention import report_attention

    attention = report_attention(report)
    closed = bool(isinstance(report, dict) and report.get("scheduled_closed_period") is True)
    revision = (f"{report_date.isoformat()}:{attention.get('attention_kind', '')}:"
                f"{attention.get('attention_pair', '')}")
    if closed:
        # A final report replaces a manual in-progress report for this date.
        # Keep the suffix stable so recovery never creates another card.
        revision += ":closed"

    async def publish(session):
        await FinnCoachFeedService(session).publish(
            user_id=user_id,
            event_key=f"{report_type}-report:{report_date.isoformat()}",
            event_type="periodic_report_ready",
            subject_type="report",
            subject_id=f"{report_type}:{report_date.isoformat()}",
            subject=report_type,
            symbol=None,
            evidence={"report_type": report_type, "report_date": report_date.isoformat(),
                      "scheduled_closed_period": closed,
                      **attention},
            source_observed_at=datetime.now(timezone.utc),
            priority=2,
            revision=revision,
        )
        await session.commit()

    try:
        run_celery_isolated_session(publish)
    except Exception:
        logger.exception("Unable to publish %s report feed item for user %s", report_type, user_id)
