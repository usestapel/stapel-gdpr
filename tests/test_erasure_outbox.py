# ruff: noqa: F811 - fixtures are imported by name
"""The retry with the transactional outbox on: production's default mode.

The rest of the suite runs with ``OUTBOX_ENABLED: False``, where an emit runs
its subscribers inside the emitting transaction.
"""
from datetime import timedelta

import pytest
from django.utils import timezone

from stapel_core.django.outbox.models import OutboxEvent
from stapel_core.django.outbox.relay import dispatch_pending

from stapel_gdpr.models import ErasurePart, ErasureRequest
from stapel_gdpr.tasks import sweep_deletion_deadlines
from tests.support import gdpr_conf
from tests.test_erasure_retry import (  # noqa: F401 - fixtures
    ANSWERING,
    DELETED,
    DELETING,
    RAISING,
    _due_closure,
    _events,
    _reset,
    _run_worker,
    providers,
)
from tests.test_erasure_stuck_signal import RAISING as STUCK_RAISING
from tests.test_erasure_stuck_signal import STUCK

# Real commits: delivery happens in on_commit.
pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _outbox(settings):
    settings.STAPEL_COMM = {"OUTBOX_ENABLED": True, "ACTION_TRANSPORT": "inprocess"}
    STUCK.clear()
    STUCK_RAISING.clear()
    yield
    STUCK_RAISING.clear()


def _drain():
    """What ``dispatch_outbox`` does, with every row's backoff over."""
    OutboxEvent.objects.filter(dispatched_at=None).update(next_attempt_at=timezone.now())
    while dispatch_pending()[0]:
        pass
    assert not OutboxEvent.objects.filter(dispatched_at=None).exists()


def _sent(topic):
    return OutboxEvent.objects.filter(topic=topic).count()


def _time_out(closure):
    ErasurePart.objects.filter(request__closure=closure).exclude(
        state=ErasurePart.STATE_DONE,
    ).update(deadline=timezone.now() - timedelta(minutes=1))
    assert sweep_deletion_deadlines() == 1


def test_a_failed_provider_is_retried_to_completion(user, providers):
    providers[1].failures = 1
    closure = _run_worker(_due_closure(user))
    assert closure.status == DELETING
    assert _sent("user.deleted") == 0

    _run_worker(closure)
    _drain()
    closure.refresh_from_db()
    assert closure.status == DELETED
    assert _sent("gdpr.erasure.requested") == _sent("user.deleted") == 1
    assert _events(user, "user.deleted") == 1


def test_a_silent_owner_is_asked_again(settings, user):
    settings.STAPEL_GDPR = gdpr_conf(DATA_OWNERS=["remote"], DATA_OWNERS_VERSION="ob-1")
    closure = _run_worker(_due_closure(user))
    _time_out(closure)
    ANSWERING.add("remote")
    _run_worker(closure)
    _drain()
    closure.refresh_from_db()
    assert closure.status == DELETED
    assert _sent("gdpr.erasure.requested") == 2
    assert _sent("user.deleted") == 1


def test_a_raising_subscriber_is_the_relays_problem(settings, user):
    """It neither fails the attempt nor loses the request."""
    settings.STAPEL_GDPR = gdpr_conf(DATA_OWNERS=["remote"], DATA_OWNERS_VERSION="ob-2")
    ANSWERING.add("remote")
    RAISING.append(RuntimeError("owner is down"))
    closure = _run_worker(_due_closure(user))
    assert (closure.status, closure.erasure_attempts) == (DELETING, 0)
    assert ErasureRequest.objects.get().state == ErasureRequest.STATE_ERASING

    _drain()
    closure.refresh_from_db()
    assert closure.status == DELETED


def test_the_stuck_transition_commits_and_its_event_is_redelivered(settings, user, providers):
    settings.STAPEL_GDPR = {**settings.STAPEL_GDPR, "ERASURE_MAX_ATTEMPTS": 1}
    providers[1].failures = 9
    STUCK_RAISING.append(RuntimeError("pager is down"))
    closure = _run_worker(_due_closure(user))
    assert closure.is_erasure_stuck
    assert STUCK == []
    _drain()
    _run_worker(closure)
    assert [p["closure_id"] for p in STUCK] == [closure.pk]
    assert _sent("gdpr.erasure.stuck") == 1
