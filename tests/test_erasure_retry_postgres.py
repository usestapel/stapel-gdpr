"""Workers and receipts racing on a real PostgreSQL: one finalisation.

SQLite has no row locks and one writer, so it cannot show either race.
"""
import os
import threading
import time
from datetime import timedelta

import pytest
from django.db import connection, connections
from django.utils import timezone

from stapel_gdpr import lifecycle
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
    AccountClosureRequest.objects.filter(pk=closure.pk).update(
        erasure_next_attempt_at=timezone.now(),
    )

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


def test_a_worker_waits_for_an_open_cancellation_and_loses(user, providers, monkeypatch):  # noqa: F811
    """The cancellation holds the row; the worker has already read it as due."""
    closure = _due_closure(user)
    locked, claiming = threading.Event(), threading.Event()
    set_active, claim = lifecycle.set_active, gdpr_orchestrator._claim_closure

    def slow_set_active(*args, **kwargs):  # inside the cancelling transaction
        locked.set()
        assert claiming.wait(timeout=20)
        time.sleep(0.5)  # the worker's UPDATE is blocked on the row by now
        return set_active(*args, **kwargs)

    def claim_while_locked(*args):
        claiming.set()
        return claim(*args)

    monkeypatch.setattr(lifecycle, "set_active", slow_set_active)
    monkeypatch.setattr(gdpr_orchestrator, "_claim_closure", claim_while_locked)

    def work():
        assert locked.wait(timeout=20)
        process_expired_grace_periods()

    _run_together(lambda: gdpr_orchestrator.cancel_closure(user.pk), work)
    closure.refresh_from_db()
    assert closure.status == AccountClosureRequest.STATUS_CANCELLED
    assert [p.anonymized for p in providers] == [0, 0]
    assert not ErasureRequest.objects.exists()


def test_a_run_whose_claim_expired_is_overtaken(user, providers):  # noqa: F811
    """A is inside a provider on its own connection while B takes over."""
    steady, flaky = providers
    closure = _due_closure(user)
    original = steady.delete
    a_inside, b_done = threading.Event(), threading.Event()

    def delete(user_id):
        if not a_inside.is_set():
            a_inside.set()
            assert b_done.wait(timeout=20)
        original(user_id)

    steady.delete = delete

    def b():
        try:
            assert a_inside.wait(timeout=20)
            AccountClosureRequest.objects.filter(pk=closure.pk).update(
                erasure_next_attempt_at=timezone.now() - timedelta(seconds=1),
            )
            process_expired_grace_periods()
        finally:
            b_done.set()

    _run_together(process_expired_grace_periods, b)
    closure.refresh_from_db()
    assert closure.status == AccountClosureRequest.STATUS_DELETED
    assert (steady.deleted, flaky.deleted) == (2, 1)
    assert ErasureRequest.objects.filter(closure=closure).count() == 1
    assert _events(user, "user.deleted") == 1


def test_two_workers_mark_a_closure_stuck_once(settings, user, providers):  # noqa: F811
    from tests.test_erasure_stuck_signal import STUCK

    STUCK.clear()
    closure = _due_closure(user)
    AccountClosureRequest.objects.filter(pk=closure.pk).update(
        status=AccountClosureRequest.STATUS_DELETING, erasure_attempts=10,
        erasure_last_error="flaky:RuntimeError", erasure_next_attempt_at=timezone.now(),
    )
    _run_together(process_expired_grace_periods, process_expired_grace_periods)
    closure.refresh_from_db()
    assert closure.is_erasure_stuck
    assert len(STUCK) == 1


def test_two_requests_for_one_account_open_one_closure(user, slow):
    """Both see an account on file; the second must not close it again."""
    refused = []

    def ask():
        try:
            gdpr_orchestrator.request_erasure(
                "account", str(user.pk), origin="admin", close_active_account=True,
            )
        except ValueError as exc:
            refused.append(str(exc))

    _run_together(ask, ask)
    assert AccountClosureRequest.objects.count() == 1
    assert AccountClosureRequest.objects.get().status == AccountClosureRequest.STATUS_DELETED
    assert [p.deleted for p in slow] == [1, 1]
    assert refused == ["closure_already_pending"]


def test_one_key_delivered_twice_at_once_is_one_account_erasure(user, slow):
    opened = []

    def ask():
        opened.append(gdpr_orchestrator.request_erasure(
            "account", str(user.pk), idempotency_key="k", close_active_account=True,
        ).pk)

    _run_together(ask, ask)
    assert len(opened) == 2 and len(set(opened)) == 1
    assert AccountClosureRequest.objects.count() == 1


@pytest.mark.parametrize("first", ["erasure", "closure"])
def test_an_erasure_and_a_closure_by_the_user_leave_one_closure(
    user, providers, first, monkeypatch,  # noqa: F811
):
    """Whoever locks the user row second finds the closure of the first."""
    locked = threading.Event()
    set_active = lifecycle.set_active

    def slow_set_active(*args, **kwargs):  # inside the first transaction
        locked.set()
        time.sleep(0.5)
        return set_active(*args, **kwargs)

    monkeypatch.setattr(lifecycle, "set_active", slow_set_active)
    refused = []

    def erase():
        gdpr_orchestrator.request_erasure("account", str(user.pk), close_active_account=True)

    def close():
        gdpr_orchestrator.initiate_closure(user.pk)

    def second(fn):
        def run():
            assert locked.wait(timeout=20)
            try:
                fn()
            except ValueError as exc:
                refused.append(str(exc))
        return run

    a, b = (erase, close) if first == "erasure" else (close, erase)
    _run_together(a, second(b))
    assert refused == ["closure_already_pending"]
    closure = AccountClosureRequest.objects.get()
    assert closure.status == (
        AccountClosureRequest.STATUS_DELETED if first == "erasure"
        else AccountClosureRequest.STATUS_GRACE
    )
