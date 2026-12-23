"""Account erasures that have not finished, as numbers an alert can fire on.

``gdpr_closure_erasures{state}``                    gauge — closures in
    ``deleting``: ``pending`` (being retried or awaiting receipts) and
    ``stuck`` (attempts exhausted, an operator is needed).
``gdpr_closure_erasure_oldest_age_seconds{state}``  gauge — how long ago the
    grace period of the oldest one ended.
``gdpr_closure_erasure_failures_total{provider}``   counter — failed attempts.
``gdpr_closure_erasure_processing_enabled``         gauge — 0 while
    ``ERASURE_PROCESSING_ENABLED`` is off.

Recorded through ``stapel_core.observability.metrics``; both gauge states are
always written, zero included, because an alert over a series that has never
existed does not fire.
"""
import logging

from django.utils import timezone

logger = logging.getLogger(__name__)

ERASURES_METRIC = 'gdpr_closure_erasures'
OLDEST_AGE_METRIC = 'gdpr_closure_erasure_oldest_age_seconds'
ENABLED_METRIC = 'gdpr_closure_erasure_processing_enabled'
FAILURES_METRIC = 'gdpr_closure_erasure_failures_total'

STATE_PENDING = 'pending'
STATE_STUCK = 'stuck'


def count_failure(provider: str) -> None:
    """Count one failed erasure attempt against *provider*."""
    from stapel_core.observability import metrics

    metrics.counter(
        FAILURES_METRIC, labels={'provider': provider},
        description='Failed account erasure attempts, by what failed',
    )


def refresh_erasure_gauges() -> None:
    """Set the pending/stuck gauges from the closure table. Never raises."""
    try:
        from django.db.models import Count, Min

        from stapel_core.observability import metrics

        from .models import AccountClosureRequest

        from .orchestrator import erasure_processing_enabled

        metrics.gauge(
            ENABLED_METRIC, int(erasure_processing_enabled()),
            description='1 while account erasures are processed, 0 while switched off',
            multiprocess_mode='livemostrecent',
        )
        now = timezone.now()
        unfinished = AccountClosureRequest.objects.filter(
            status=AccountClosureRequest.STATUS_DELETING,
        )
        for state, is_pending in ((STATE_PENDING, True), (STATE_STUCK, False)):
            row = unfinished.filter(erasure_stuck_at__isnull=is_pending).aggregate(
                n=Count('pk'), oldest=Min('grace_ends_at'),
            )
            age = max((now - row['oldest']).total_seconds(), 0) if row['oldest'] else 0
            # Every process reads the same rows, so the freshest value wins.
            metrics.gauge(
                ERASURES_METRIC, row['n'], labels={'state': state},
                description='Account closures whose erasure has not completed',
                multiprocess_mode='livemostrecent',
            )
            metrics.gauge(
                OLDEST_AGE_METRIC, age, labels={'state': state},
                description='Age of the oldest incomplete account erasure since its grace ended',
                multiprocess_mode='livemostrecent',
            )
    except Exception:
        logger.warning('GDPR erasure gauges not refreshed', exc_info=True)
