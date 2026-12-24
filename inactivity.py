"""Closure of accounts nobody uses. Off unless a host turns it on.

``STAPEL_GDPR["INACTIVITY_CLOSURE_ENABLED"]`` enables it. An account is closed
only when all of this holds:

* its last known activity is at least :data:`THRESHOLD` old. Activity is the
  newest of ``last_login``, a cancelled closure and what the host's
  ``INACTIVITY_ACTIVITY_PROVIDER`` measured;
* :class:`~stapel_gdpr.models.InactivityWarning` records a final warning that
  the notification transport accepted after that activity and at least
  :data:`FINAL_WARNING_LEAD` ago;
* it is not staff, not under a legal hold and not vetoed by the host.

What cannot be determined keeps the account: no provider, a provider that
raises or returns something other than an aware datetime, a veto that raises.
"""
from __future__ import annotations

import logging
import math
from collections import Counter
from datetime import datetime, timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Max
from django.utils import timezone
from django.utils.module_loading import import_string

from . import lifecycle
from .conf import gdpr_settings, parse_switch
from .models import AccountClosureRequest, InactivityWarning, LegalHold

logger = logging.getLogger(__name__)

#: Without activity for this long, an account is inactive.
THRESHOLD = timedelta(days=365)
#: How long before the threshold the first letter goes.
FIRST_WARNING_LEAD = timedelta(days=60)
#: How long before the threshold the final letter goes, and how old its record
#: has to be before the account may be closed.
FINAL_WARNING_LEAD = timedelta(days=14)

SWITCH = "INACTIVITY_CLOSURE_ENABLED"
ACTIVITY_PROVIDER = "INACTIVITY_ACTIVITY_PROVIDER"
VETO = "INACTIVITY_CLOSURE_VETO"

#: What a run counts. Every account it looks at is in exactly one of these;
#: ``never_signed_in`` is counted apart, those accounts are not looked at.
OUTCOMES = (
    "closed",
    "warned_first",
    "warned_final",
    "waiting",
    "active",
    "unmeasured",
    "vetoed",
    "veto_failed",
    "staff",
    "held",
    "closing",
    "no_address",
    "send_failed",
    "failed",
)


def closure_switch() -> bool | None:
    """``INACTIVITY_CLOSURE_ENABLED`` as written; None = not understood."""
    return parse_switch(gdpr_settings.INACTIVITY_CLOSURE_ENABLED)


def closure_enabled() -> bool:
    """A value that is not understood means no, and is ``gdpr.E029``."""
    return closure_switch() is True


def run() -> dict[str, int]:
    """One pass over the accounts whose last sign-in is old enough for a letter."""
    now = timezone.now()
    provider = _load(ACTIVITY_PROVIDER)
    veto = _load(VETO)
    counts: Counter = Counter(dict.fromkeys(OUTCOMES, 0))

    accounts = get_user_model().objects.filter(is_active=True)
    candidates = accounts.filter(last_login__lte=now - THRESHOLD + FIRST_WARNING_LEAD)
    for user_id in list(candidates.values_list("pk", flat=True)):
        try:
            outcome = _process(user_id, now, provider, veto)
        except Exception as e:  # noqa: BLE001 - one account must not stop the rest
            logger.error(
                "inactivity check failed [user=%s error=%s]", user_id, type(e).__name__,
            )
            outcome = "failed"
        if outcome is not None:
            counts[outcome] += 1

    result = dict(counts)
    result["never_signed_in"] = accounts.filter(last_login__isnull=True).count()
    logger.info(
        "GDPR inactivity check: %s",
        " ".join(f"{name}={count}" for name, count in result.items()),
    )
    return result


def _process(user_id, now, provider, veto) -> str | None:
    user = lifecycle.find_user(user_id)
    if user is None or not user.is_active:
        return None
    if _is_staff(user):
        return "staff"
    if LegalHold.is_held(user_id):
        return "held"
    if _has_open_closure(user_id):
        return "closing"

    recorded = _recorded_activity(user)
    if recorded is None:
        return None
    measured = _measured_activity(provider, user)
    if measured is None:
        return "unmeasured"
    activity = max(recorded, measured)
    if activity > now - THRESHOLD + FIRST_WARNING_LEAD:
        return "active"

    refusal = _veto_outcome(veto, user)
    if refusal:
        return refusal

    notice = InactivityWarning.objects.filter(user_id=user_id).first()
    if not _is_current(notice, "final_sent_at", activity):
        if activity <= now - THRESHOLD + FINAL_WARNING_LEAD:
            return _warn(user, "final_sent_at", activity, now)
        if not _is_current(notice, "first_sent_at", activity):
            return _warn(user, "first_sent_at", activity, now)
        return "waiting"
    if not _may_close(notice, activity, now):
        return "waiting"
    return _close(user_id, measured, now)


def _is_staff(user) -> bool:
    return any(
        getattr(user, name, None) for name in ("is_staff", "is_superuser", "staff_roles")
    )


def _has_open_closure(user_id) -> bool:
    return AccountClosureRequest.objects.filter(
        user_id=user_id,
        status__in=[AccountClosureRequest.STATUS_GRACE, AccountClosureRequest.STATUS_DELETING],
    ).exists()


def _recorded_activity(user) -> datetime | None:
    """The newest sign-in or cancelled closure. None without any sign-in.

    Cancelling says "keep my account" and does not move ``last_login``.
    """
    if user.last_login is None:
        return None
    cancelled = AccountClosureRequest.objects.filter(user_id=user.pk).aggregate(
        at=Max("cancelled_at"),
    )["at"]
    return max(user.last_login, cancelled) if cancelled else user.last_login


def _measured_activity(provider, user) -> datetime | None:
    """What the host's provider answers, or None when it is not an answer."""
    if provider is None:
        return None
    try:
        with transaction.atomic():
            answer = provider(user)
    except Exception as e:  # noqa: BLE001
        logger.error(
            '%s raised, the account is kept [user=%s error=%s]',
            ACTIVITY_PROVIDER, user.pk, type(e).__name__,
        )
        return None
    if answer is None:
        return None
    if not isinstance(answer, datetime) or timezone.is_naive(answer):
        logger.error(
            '%s returned a %s, not an aware datetime: the account is kept [user=%s]',
            ACTIVITY_PROVIDER, type(answer).__name__, user.pk,
        )
        return None
    return answer


def _veto_outcome(veto, user) -> str | None:
    if veto is None:
        # Set but not importable: nobody can say what it would have refused.
        return "veto_failed" if gdpr_settings.INACTIVITY_CLOSURE_VETO else None
    try:
        with transaction.atomic():
            refused = bool(veto(user))
    except Exception as e:  # noqa: BLE001
        logger.error(
            '%s raised, the account is kept [user=%s error=%s]', VETO, user.pk, type(e).__name__,
        )
        return "veto_failed"
    return "vetoed" if refused else None


def _load(key):
    """The callable a dotted-path setting names; None when unset or unusable."""
    dotted = str(getattr(gdpr_settings, key) or "")
    if not dotted:
        return None
    try:
        target = import_string(dotted)
    except Exception as e:  # noqa: BLE001 - the module may raise anything
        logger.error('STAPEL_GDPR["%s"]=%r cannot be imported: %s', key, dotted, type(e).__name__)
        return None
    if not callable(target):
        logger.error('STAPEL_GDPR["%s"]=%r is not callable', key, dotted)
        return None
    return target


def _is_current(notice, field: str, activity) -> bool:
    """Was this letter sent, and has the account been quiet since?"""
    sent_at = getattr(notice, field, None)
    return sent_at is not None and sent_at > activity


def _may_close(notice, activity, now) -> bool:
    return (
        activity <= now - THRESHOLD
        and _is_current(notice, "final_sent_at", activity)
        and notice.final_sent_at <= now - FINAL_WARNING_LEAD
    )


def _warn(user, field: str, activity, now) -> str:
    """Send one letter and record it, in that order.

    The record is locked, so overlapping runs send one letter. A crash between
    the two sends it again; it never leaves a record without a letter.
    """
    if not user.email:
        return "no_address"
    days = math.ceil((activity + THRESHOLD - now) / timedelta(days=1))
    if field == "final_sent_at":
        days = max(days, FINAL_WARNING_LEAD.days)
    with transaction.atomic():
        InactivityWarning.objects.get_or_create(user_id=user.pk)
        notice = InactivityWarning.objects.select_for_update().get(user_id=user.pk)
        if _is_current(notice, field, activity):
            return "waiting"
        if not _send(user, "gdpr.inactivity_warning", {"days_remaining": days}):
            return "send_failed"
        setattr(notice, field, timezone.now())
        notice.save(update_fields=[field])
    return "warned_final" if field == "final_sent_at" else "warned_first"


def _close(user_id, measured, now) -> str:
    """Close the account if everything still holds under the lock on its row."""
    from .orchestrator import gdpr_orchestrator

    with transaction.atomic():
        user = lifecycle.find_user(user_id, lock=True)
        if user is None or not user.is_active:
            return "closing"
        if _is_staff(user):
            return "staff"
        recorded = _recorded_activity(user)
        notice = InactivityWarning.objects.filter(user_id=user_id).first()
        if recorded is None or not _may_close(notice, max(recorded, measured), now):
            return "active"
        gdpr_orchestrator.initiate_closure(
            user_id, trigger=AccountClosureRequest.TRIGGER_INACTIVITY,
        )
    _send(user, "gdpr.inactivity_closed", {})
    return "closed"


def _send(user, notification_type: str, variables: dict) -> bool:
    """True only when the notification transport accepted the letter."""
    from stapel_core.notifications import request_notification

    try:
        accepted = request_notification(
            email=user.email, notification_type=notification_type, variables=variables,
        ) is True
    except Exception as e:  # noqa: BLE001
        logger.error(
            "inactivity letter failed [user=%s type=%s error=%s]",
            user.pk, notification_type, type(e).__name__,
        )
        return False
    if not accepted:
        logger.error(
            "inactivity letter not accepted [user=%s type=%s]", user.pk, notification_type,
        )
    return accepted
