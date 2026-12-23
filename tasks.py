"""
CRON workers for GDPR processing.

Celery is optional (the ``celery`` extra). With it installed every job is a
celery task under ``stapel_gdpr.tasks.<name>``; register the schedule::

    CELERY_BEAT_SCHEDULE = {
        **get_gdpr_beat_schedule(),
        ...
    }

Without it every job is a core :class:`~stapel_core.background.InlineTask`:
``delay``/``apply_async`` run it in the calling process, and the periodic
sweeps are run from cron.
"""
import logging
from datetime import timedelta

from django.utils import timezone

from stapel_core.background import InlineTask, background_task

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data export
# ---------------------------------------------------------------------------

def _run_data_export(request_id: int) -> None:
    from .orchestrator import gdpr_orchestrator
    gdpr_orchestrator.run_export(request_id)


@background_task(bind=True, max_retries=3, default_retry_delay=300)
def run_data_export(self, request_id: int) -> None:
    """Generate export archive for a single request (monolith mode).

    With celery a failure is retried (3 times, 300 s apart). Inline there is
    no retry ladder: the failure is logged and the request stays pending for
    ``sweep_pending_exports``, which assembles it at the deadline.
    """
    try:
        _run_data_export(request_id)
    except Exception as e:
        logger.error('run_data_export failed [request=%s]: %s', request_id, e)
        if isinstance(self, InlineTask):
            return
        raise self.retry(exc=e)


@background_task()
def sweep_pending_exports():
    """Assemble partial archives for export requests that have exceeded their 24h deadline.

    Runs hourly. Catches services that went down mid-export or simply never responded.
    """
    from .orchestrator import gdpr_orchestrator
    gdpr_orchestrator.sweep_deadlines()


#: Retry spacing for an archive whose deletion is unconfirmed:
#: base * 2**(attempts-1), capped. Retries never stop — the archive is a
#: personal-data dump — but every failure is logged at ERROR.
CLEANUP_BACKOFF_BASE = timedelta(minutes=15)
CLEANUP_BACKOFF_CAP = timedelta(hours=24)


def _cleanup_backoff(attempts: int) -> timedelta:
    """Delay before retry number *attempts* + 1 of an archive deletion."""
    exponent = min(max(attempts - 1, 0), 16)
    return min(CLEANUP_BACKOFF_BASE * (2 ** exponent), CLEANUP_BACKOFF_CAP)


def _retire_archive(req, stored: str) -> str:
    """Delete *stored* and record the outcome on *req*'s row.

    The key is forgotten only when the store confirmed the object deleted or
    absent. Otherwise the row keeps it, is flagged ``cleanup_pending`` and
    gets its next attempt time, so a later purge retries instead of leaving
    an archive nobody can find. Returns the ``export_store.REMOVAL_*``
    outcome.
    """
    from . import export_store
    from .models import DataExportRequest

    outcome = export_store.remove_archive(stored)
    rows = DataExportRequest.objects.filter(pk=req.pk, archive_path=stored)
    if outcome == export_store.REMOVAL_FAILED:
        attempts = (req.cleanup_attempts or 0) + 1
        rows.update(
            cleanup_pending=True,
            cleanup_attempts=attempts,
            cleanup_next_attempt_at=timezone.now() + _cleanup_backoff(attempts),
        )
        logger.error(
            'GDPR archive deletion unconfirmed, will retry '
            '[request=%s key=%s attempt=%s]', req.pk, stored, attempts,
        )
    else:
        rows.update(
            archive_path=None,
            cleanup_pending=False,
            cleanup_next_attempt_at=None,
        )
    return outcome


def expire_export(req) -> None:
    """Retire one export: revoke its download, then delete its archive.

    Shared by the download view (a token spent too late) and the scheduled
    purge. The revocation does not depend on the deletion: the token and the
    READY status go at once. The archive key stays on the row until the
    export store confirms the object deleted or absent; a failed or
    unprovable delete leaves the row ``cleanup_pending`` for the retry pass
    of :func:`purge_expired_exports`.
    """
    from .models import DataExportRequest

    DataExportRequest.objects.filter(pk=req.pk).update(
        status=DataExportRequest.STATUS_EXPIRED,
        download_token=None,
        download_token_hash=None,
    )
    stored = req.archive_path
    if not stored:
        return
    next_at = req.cleanup_next_attempt_at
    if req.cleanup_pending and next_at and next_at > timezone.now():
        return  # backing off; the retry pass owns it
    _retire_archive(req, stored)


@background_task()
def purge_expired_exports() -> int:
    """Retire exports whose download window closed. Returns the count.

    Archives used to be written to the local filesystem and left there: a
    complete personal-data dump per user, kept forever, with a token that
    stayed valid for a week. Retention has to be enforced by something that
    runs, so this is a scheduled task with a number in the log rather than a
    sentence in the docs.

    The count is the requests retired in this run plus the archives a retry
    confirmed gone. An archive whose deletion fails keeps its key and is
    retried here with backoff until the store confirms it.
    """
    from django.db.models import Q

    from .models import DataExportRequest

    now = timezone.now()
    stale = DataExportRequest.objects.filter(
        download_expires_at__lte=now,
    ).exclude(status=DataExportRequest.STATUS_EXPIRED)

    purged = 0
    for req in stale:
        expire_export(req)
        purged += 1

    # Consumed downloads keep no archive either — the row survives as a
    # record of the request, the ZIP does not.
    orphans = DataExportRequest.objects.filter(
        download_consumed_at__isnull=False,
        cleanup_pending=False,
    ).exclude(archive_path=None)
    for req in orphans:
        expire_export(req)
        purged += 1

    from . import export_store

    due = DataExportRequest.objects.filter(cleanup_pending=True).filter(
        Q(cleanup_next_attempt_at__isnull=True) | Q(cleanup_next_attempt_at__lte=now),
    ).exclude(archive_path=None)
    for req in due:
        if _retire_archive(req, req.archive_path) != export_store.REMOVAL_FAILED:
            purged += 1

    if purged:
        logger.info('GDPR export purge: %s archives removed', purged)
    return purged


@background_task()
def reconcile_export_store() -> int:
    """Compare the export store with the request rows; delete what nobody owns.

    Daily. Two directions:

    * DB -> store: a retired request (expired or download spent) that still
      names a key is flagged ``cleanup_pending`` so the purge retries it.
    * store -> DB: a key is deleted only when it has exactly the
      :func:`~stapel_gdpr.export_store.archive_key` shape
      (``exports/<uuid4>/export_<id>[_<suffix>].zip``), its correlation id
      and id belong to a retired request, and no row names it. Anything
      else in the store — a foreign file, a malformed key, an archive of a
      live or in-progress request, a request with no row — is left alone.
      This finds archives whose key was forgotten (releases before 0.9.6
      forgot it on a failed delete).

    The retired set is read before the named set: a request is retired for
    good, while one that turns READY between the reads has already committed
    its key, which the later read then sees.

    Returns the number of archives deleted plus rows flagged. A store that
    cannot be listed is logged and skipped, never read as empty.
    """
    from django.db.models import Q

    from . import export_store
    from .models import DataExportRequest

    retired = (
        Q(status=DataExportRequest.STATUS_EXPIRED)
        | Q(download_consumed_at__isnull=False)
    )
    flagged = DataExportRequest.objects.filter(retired, cleanup_pending=False).exclude(
        archive_path=None,
    ).update(cleanup_pending=True, cleanup_next_attempt_at=timezone.now())

    try:
        keys = export_store.list_archive_keys()
    except Exception as e:  # noqa: BLE001 - an unlistable store is reported, not emptied
        logger.error('GDPR export store reconciliation could not list the store: %s', e)
        return flagged

    candidates = {}
    for key in keys:
        parsed = export_store.parse_archive_key(key)
        if parsed is not None:
            candidates[key] = parsed
    if not candidates:
        return flagged

    retired_ids = set(
        DataExportRequest.objects.filter(retired)
        .filter(correlation_id__in={cid for cid, _ in candidates.values()})
        .values_list('correlation_id', 'pk')
    )
    named = set(
        DataExportRequest.objects.filter(archive_path__in=list(candidates))
        .values_list('archive_path', flat=True)
    )

    deleted = 0
    for key, (cid, request_id) in candidates.items():
        if key in named or (cid, request_id) not in retired_ids:
            continue
        outcome = export_store.remove_archive(key)
        if outcome == export_store.REMOVAL_DELETED:
            deleted += 1
            logger.warning('GDPR export store: deleted unowned archive [key=%s]', key)
        elif outcome == export_store.REMOVAL_FAILED:
            logger.error('GDPR export store: could not delete unowned archive [key=%s]', key)

    return deleted + flagged


@background_task()
def sweep_deletion_deadlines() -> int:
    """Time out erasure parts whose owner never confirmed. Returns the count.

    A timed-out part keeps blocking the DELETED status, flips its request to
    TIMEOUT and emits ``gdpr.erasure.timeout`` — this task is what makes an
    owner's silence visible instead of eternal. Subject-agnostic since
    0.5.0: it sweeps entity erasures exactly as it sweeps account ones.
    """
    from .orchestrator import gdpr_orchestrator

    return gdpr_orchestrator.sweep_deletion_deadlines()


@background_task()
def probe_data_owners() -> str:
    """Ask every declared data owner to prove its erasure path is consumed.

    Daily. Owners answer ``gdpr.owner.alive`` from the same subscriber that
    handles erasure, and the answers land in ``DataOwnerHealth`` — which
    ``gdpr.W006`` reads at boot. Unwired, an owner with no consumer process
    is discoverable only by waiting for an erasure to time out, which is how
    seven silent owners survived a fleet for months.
    """
    from .orchestrator import gdpr_orchestrator

    return gdpr_orchestrator.probe_data_owners()


# ---------------------------------------------------------------------------
# DSAR deadlines
# ---------------------------------------------------------------------------

@background_task()
def sweep_dsar_deadlines() -> int:
    """Emit ``gdpr.dsar.overdue`` for every missed DSAR clock. Returns the count.

    Daily. Two deadlines, both statutory: the acknowledgement (three
    business days, normally met by the automated one at intake) and the
    resolution (thirty days). Emitted once per deadline per request —
    ``overdue_notified_at`` is the idempotency mark, so a daily sweep does
    not turn one missed deadline into a daily alarm nobody reads.
    """
    from stapel_core.comm import mutate_and_emit

    from .models import DsarRequest

    now = timezone.now()
    open_states = [
        DsarRequest.STATE_RECEIVED,
        DsarRequest.STATE_ACKNOWLEDGED,
        DsarRequest.STATE_IN_PROGRESS,
    ]

    def _emit(dsar, deadline: str, due_at) -> None:
        with mutate_and_emit() as emit:
            DsarRequest.objects.filter(pk=dsar.pk).update(overdue_notified_at=now)
            emit(
                'gdpr.dsar.overdue',
                {
                    'dsar_id': dsar.pk,
                    'kind': dsar.kind,
                    'channel': dsar.channel,
                    'state': dsar.state,
                    'deadline': deadline,
                    'due_at': due_at.isoformat(),
                    'received_at': dsar.received_at.isoformat(),
                },
                key=str(dsar.pk),
            )

    count = 0
    unacknowledged = DsarRequest.objects.filter(
        ack_sent_at__isnull=True,
        ack_due_at__lte=now,
        overdue_notified_at__isnull=True,
        state__in=open_states,
    )
    for dsar in unacknowledged:
        _emit(dsar, 'acknowledgement', dsar.ack_due_at)
        logger.error('GDPR DSAR acknowledgement overdue [dsar=%s due=%s]',
                     dsar.pk, dsar.ack_due_at.isoformat())
        count += 1

    unresolved = DsarRequest.objects.filter(
        resolve_due_at__lte=now,
        overdue_notified_at__isnull=True,
        state__in=open_states,
    )
    for dsar in unresolved:
        _emit(dsar, 'resolution', dsar.resolve_due_at)
        logger.error('GDPR DSAR resolution overdue [dsar=%s due=%s]',
                     dsar.pk, dsar.resolve_due_at.isoformat())
        count += 1

    return count


# ---------------------------------------------------------------------------
# Account closure worker
# ---------------------------------------------------------------------------

@background_task()
def process_expired_grace_periods():
    """Execute deletion for accounts whose 30-day grace period has elapsed.

    Also retries every erasure left unfinished (status DELETING) once its next
    attempt is due, until it completes or ``ERASURE_MAX_ATTEMPTS`` marks it
    stuck. Overlapping runs are safe: each closure is claimed atomically. One
    run takes at most ``ERASURE_RETRY_BATCH`` unfinished erasures, oldest first.

    Does nothing while ``ACCOUNT_CLOSURE_PROCESSING_ENABLED`` is off.

    Users under an unreleased legal hold are skipped — their closure stays
    in GRACE until the hold is released (GDPR Art. 17(3)).
    """
    from django.db.models import Q

    from .conf import gdpr_settings
    from .metrics import refresh_erasure_gauges
    from .models import AccountClosureRequest, LegalHold
    from .orchestrator import (
        closure_processing_enabled,
        gdpr_orchestrator,
        log_processing_disabled,
        maybe_running_in_previous_release,
    )

    if not closure_processing_enabled():
        log_processing_disabled()
        refresh_erasure_gauges()
        return

    held_user_ids = LegalHold.objects.filter(
        released_at__isnull=True,
    ).values_list('user_id', flat=True)

    now = timezone.now()
    open_rows = AccountClosureRequest.objects.exclude(
        user_id__in=held_user_ids,
    ).order_by('grace_ends_at', 'pk')
    expired = open_rows.filter(
        status=AccountClosureRequest.STATUS_GRACE, grace_ends_at__lte=now,
        erasure_stuck_at__isnull=True,
    )
    unfinished = open_rows.filter(
        Q(erasure_next_attempt_at__isnull=True) | Q(erasure_next_attempt_at__lte=now),
        status=AccountClosureRequest.STATUS_DELETING,
        erasure_stuck_at__isnull=True,
    ).exclude(maybe_running_in_previous_release())
    batch = int(gdpr_settings.ERASURE_RETRY_BATCH or 0)
    if batch > 0:
        unfinished = unfinished[:batch]
    # Read both before running either: what fails now is not due again now.
    due = [*unfinished, *expired]
    for closure in due:
        try:
            gdpr_orchestrator.execute_deletion(closure)
        except Exception as e:
            logger.error(
                'execute_deletion failed [closure=%s error=%s]', closure.pk, type(e).__name__,
            )
    refresh_erasure_gauges()


# ---------------------------------------------------------------------------
# Inactivity checker
# ---------------------------------------------------------------------------

@background_task()
def check_inactive_accounts():
    """
    Detect accounts inactive for 12 months.
    Sends warning emails at 60 days and 14 days before; initiates closure at 12 months.
    """
    from datetime import timedelta
    from django.contrib.auth import get_user_model

    User = get_user_model()
    now  = timezone.now()

    cutoff_close = now - timedelta(days=365)

    # Users to close now
    inactive_to_close = User.objects.filter(
        is_active=True,
        last_login__lte=cutoff_close,
    )
    for user in inactive_to_close:
        try:
            from .orchestrator import gdpr_orchestrator
            from .models import AccountClosureRequest
            if not AccountClosureRequest.objects.filter(
                user_id=user.pk,
                status__in=[AccountClosureRequest.STATUS_GRACE, AccountClosureRequest.STATUS_DELETING],
            ).exists():
                gdpr_orchestrator.initiate_closure(user.pk, trigger=AccountClosureRequest.TRIGGER_INACTIVITY)
                _send_inactivity_closed_email(user)
        except Exception as e:
            logger.error('inactivity closure failed [user=%s]: %s', user.pk, e)

    # 60-day and 14-day warnings (approximate — check within a 1-day window)
    for days_before, send_fn in [(60, _send_inactivity_warn_60), (14, _send_inactivity_warn_14)]:
        cutoff = now - timedelta(days=365 - days_before)
        window_start = cutoff - timedelta(hours=12)
        window_end   = cutoff + timedelta(hours=12)
        users = User.objects.filter(is_active=True, last_login__range=(window_start, window_end))
        for user in users:
            try:
                send_fn(user, days_before)
            except Exception as e:
                logger.error('inactivity warning email failed [user=%s days=%s]: %s', user.pk, days_before, e)


def _send_inactivity_warn_60(user, days: int):
    from stapel_core.notifications import request_notification
    request_notification(
        email=user.email,
        notification_type='gdpr.inactivity_warning',
        variables={'days_remaining': days},
    )


def _send_inactivity_warn_14(user, days: int):
    _send_inactivity_warn_60(user, days)


def _send_inactivity_closed_email(user):
    from stapel_core.notifications import request_notification
    request_notification(
        email=user.email,
        notification_type='gdpr.inactivity_closed',
        variables={},
    )


# ---------------------------------------------------------------------------
# Retention cleanup
# ---------------------------------------------------------------------------

@background_task()
def run_retention_cleanup():
    """Delete data that has exceeded its legal retention period.

    Data belonging to users under an unreleased legal hold is preserved —
    it must remain available for litigation/investigation.
    """
    from .models import LegalHold, ReRegistrationHash

    held_user_ids = [
        str(uid)
        for uid in LegalHold.objects.filter(
            released_at__isnull=True,
        ).values_list('user_id', flat=True)
    ]

    expired_hashes = ReRegistrationHash.objects.filter(
        expires_at__lte=timezone.now(),
    ).exclude(user_id_was__in=held_user_ids)
    count = expired_hashes.count()
    expired_hashes.delete()
    if count:
        logger.info('Retention cleanup: deleted %s expired re-registration hashes', count)


# ---------------------------------------------------------------------------
# Beat schedule helper
# ---------------------------------------------------------------------------

def get_gdpr_beat_schedule() -> dict:
    """Add to CELERY_BEAT_SCHEDULE in your Django settings (needs celery)."""
    try:
        from celery.schedules import crontab
    except ImportError as exc:
        raise ImportError(
            "get_gdpr_beat_schedule() builds celery crontab entries and needs "
            "celery installed. Without celery, run the stapel_gdpr.tasks sweeps "
            "from cron."
        ) from exc
    return {
        'gdpr-export-deadline-sweep': {
            'task': 'stapel_gdpr.tasks.sweep_pending_exports',
            'schedule': crontab(minute=0),          # every hour
        },
        'gdpr-account-closure-worker': {
            'task': 'stapel_gdpr.tasks.process_expired_grace_periods',
            'schedule': crontab(minute=30),         # every hour at :30
        },
        'gdpr-inactivity-checker': {
            'task': 'stapel_gdpr.tasks.check_inactive_accounts',
            'schedule': crontab(hour=3, minute=0),  # daily at 03:00 UTC
        },
        'gdpr-retention-cleanup': {
            'task': 'stapel_gdpr.tasks.run_retention_cleanup',
            'schedule': crontab(hour=4, minute=0),  # daily at 04:00 UTC
        },
        'gdpr-export-archive-purge': {
            'task': 'stapel_gdpr.tasks.purge_expired_exports',
            'schedule': crontab(minute=15),         # every hour at :15
        },
        'gdpr-export-store-reconcile': {
            'task': 'stapel_gdpr.tasks.reconcile_export_store',
            'schedule': crontab(hour=4, minute=30),  # daily at 04:30 UTC
        },
        'gdpr-deletion-deadline-sweep': {
            'task': 'stapel_gdpr.tasks.sweep_deletion_deadlines',
            'schedule': crontab(minute=45),         # every hour at :45
        },
        'gdpr-data-owner-probe': {
            'task': 'stapel_gdpr.tasks.probe_data_owners',
            'schedule': crontab(hour=5, minute=0),  # daily at 05:00 UTC
        },
        'gdpr-dsar-deadline-sweep': {
            'task': 'stapel_gdpr.tasks.sweep_dsar_deadlines',
            'schedule': crontab(hour=6, minute=0),  # daily at 06:00 UTC
        },
    }
