"""Workers and receipts racing on a real PostgreSQL: one finalisation.

SQLite has no row locks and one writer, so it cannot show either race.
"""
import os
import threading
import time

import pytest
from django.db import connection, connections

from stapel_gdpr.models import AccountClosureRequest, ErasureRequest
from stapel_gdpr.orchestrator import gdpr_orchestrator
from stapel_gdpr.tasks import process_expired_grace_periods
from tests.support import gdpr_conf
from tests.test_erasure_retry import (  # noqa: F401 - fixtures
    _due_closure,
    _events,
    _reset,
    providers,
)

pytestmark = [
    pytest.mark.skipif(
        not os.environ.get("STAPEL_TEST_DATABASE_URL"),
        reason="needs a real PostgreSQL: set STAPEL_TEST_DATABASE_URL",
    ),
    pytest.mark.django_db(transaction=True),
]


def _run_together(*fns):
    """Run *fns* on their own connections, released at the same moment."""
    assert connection.vendor == "postgresql"
    barrier = threading.Barrier(len(fns))
    errors = []

    def runner(fn):
        try:
            barrier.wait(timeout=20)
            fn()
        except Exception as exc:  # noqa: BLE001 - reported below
            errors.append(exc)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=runner, args=(fn,)) for fn in fns]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == []


@pytest.fixture
def slow(providers):  # noqa: F811
    """Providers slow enough for the runs to overlap."""
    for provider in providers:
        original = provider.anonymize

        def anonymize(user_id, original=original):
            original(user_id)
            time.sleep(0.3)

        provider.anonymize = anonymize
    return providers


def test_two_workers_erase_a_due_closure_once(user, slow):
    closure = _due_closure(user)
    _run_together(process_expired_grace_periods, process_expired_grace_periods)

    closure.refresh_from_db()
    assert closure.status == AccountClosureRequest.STATUS_DELETED
    assert [p.deleted for p in slow] == [1, 1]
    assert _events(user, "gdpr.erasure.requested") == 1
    assert _events(user, "user.deleted") == 1


def test_two_workers_retry_a_failed_closure_once(user, slow):
    steady, flaky = slow
    flaky.failures = 1
    closure = _due_closure(user)
    process_expired_grace_periods()
    AccountClosureRequest.objects.filter(pk=closure.pk).update(erasure_next_attempt_at=None)

    _run_together(process_expired_grace_periods, process_expired_grace_periods)

    closure.refresh_from_db()
    assert closure.status == AccountClosureRequest.STATUS_DELETED
    assert (steady.deleted, flaky.deleted) == (1, 1)
    assert _events(user, "user.deleted") == 1


def test_the_last_two_receipts_arriving_together_finalize(settings, monkeypatch):
    """Each transaction must see the other's receipt, or nobody finalizes."""
    settings.STAPEL_GDPR = gdpr_conf(
        DATA_OWNERS={"a": ["recording"], "b": ["recording"]}, DATA_OWNERS_VERSION="pg-1",
    )
    from django.db import transaction

    erasure = gdpr_orchestrator.request_erasure("recording", "rec-1")

    def receipt(owner):
        def deliver():
            # The owner's receipt travels inside its own transaction.
            with transaction.atomic():
                gdpr_orchestrator.mark_section_erased(erasure.correlation_id, owner, owner)
                time.sleep(0.3)
        return deliver

    _run_together(receipt("a"), receipt("b"))
    erasure.refresh_from_db()
    assert erasure.state == ErasureRequest.STATE_DELETED


def test_cancel_and_worker_cannot_both_win(user, slow):
    closure = _due_closure(user)

    def cancel():
        try:
            gdpr_orchestrator.cancel_closure(user.pk)
        except ValueError:
            pass

    _run_together(cancel, process_expired_grace_periods)
    closure.refresh_from_db()
    erased = slow[0].deleted == 1
    assert closure.status == (
        AccountClosureRequest.STATUS_DELETED if erased
        else AccountClosureRequest.STATUS_CANCELLED
    )
