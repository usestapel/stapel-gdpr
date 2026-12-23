# ruff: noqa: F811 - fixtures are imported by name
"""Processes of 0.9.6 still running next to this release.

0.9.6 saves ``status`` and ``correlation_id`` from the object it once read, and
cancels without a lock. This release cannot stop it; these tests pin what it
does when that happens. The supported upgrade keeps processing switched off
until no old process is left (CHANGELOG, "Upgrade").
"""
import uuid
from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import CommandError, call_command
from django.utils import timezone

from stapel_core.comm import emit

from stapel_gdpr import lifecycle
from stapel_gdpr.models import AccountClosureRequest, ErasureRequest
from stapel_gdpr.orchestrator import gdpr_orchestrator
from stapel_gdpr.tasks import process_expired_grace_periods
from tests.support import gdpr_conf
from tests.test_erasure_retry import (  # noqa: F401 - fixtures
    DELETED,
    DELETING,
    SEEN,
    _command,
    _due_closure,
    _events,
    _reset,
    _run_worker,
    providers,
)

CANCELLED = AccountClosureRequest.STATUS_CANCELLED


class OldWorker:
    """``execute_deletion`` of 0.9.6, cut at the points where it can be met."""

    def __init__(self, closure, providers=()):
        self.closure = AccountClosureRequest.objects.get(pk=closure.pk)  # its stale read
        self.providers = providers

    def save_status(self):
        self.closure.status = DELETING
        if not self.closure.correlation_id:
            self.closure.correlation_id = str(uuid.uuid4())
        self.closure.save(update_fields=["status", "correlation_id", "registry_version"])

    def open_request(self, age=timedelta(0)):
        self.request = gdpr_orchestrator.request_erasure(
            "account", str(self.closure.user_id), closure=self.closure,
            correlation_id=self.closure.correlation_id,
        )
        ErasureRequest.objects.filter(pk=self.request.pk).update(
            requested_at=timezone.now() - age,
        )

    def finish(self):
        for provider in self.providers:
            provider.anonymize(self.closure.user_id)
            provider.delete(self.closure.user_id)
            self.request.parts.get(owner=provider.section).record_receipt()
        lifecycle.erase_identity(self.closure.user_id)
        self.closure.identity_erased_at = timezone.now()
        self.closure.local_erasure_done = True
        self.closure.save(update_fields=["identity_erased_at", "local_erasure_done"])
        emit("user.deleted", {
            "user_id": str(self.closure.user_id), "trigger": self.closure.trigger,
            "correlation_id": self.closure.correlation_id,
        })
        gdpr_orchestrator._maybe_finalize(self.request)


def old_cancel(closure):
    """0.9.6 ``cancel_closure`` after it read the row in GRACE."""
    row = AccountClosureRequest.objects.get(pk=closure.pk)
    row.status, row.cancelled_at = CANCELLED, timezone.now()
    row.save(update_fields=["status", "cancelled_at"])
    lifecycle.set_active(row.user_id, True)


def _during(provider, action):
    """Run *action* once, while *provider* is erasing."""
    original = provider.delete

    def delete(user_id):
        provider.delete = original
        action()
        original(user_id)

    provider.delete = delete


@pytest.mark.django_db
class TestOldWorkerOverwritesTheClosure:
    """(i) It read the row in grace, before this release claimed it."""

    def test_the_new_run_stops_and_leaves_the_old_one_to_finish(self, user, providers):
        steady, flaky = providers
        closure = _due_closure(user)
        old = OldWorker(closure, providers)
        _during(steady, lambda: (old.save_status(), old.open_request()))
        _run_worker(closure)

        assert closure.status == DELETING
        assert closure.correlation_id == old.closure.correlation_id
        assert (steady.deleted, flaky.deleted) == (1, 0)
        assert closure.identity_erased_at is None
        assert _events(user, "user.deleted") == 0

        old.finish()
        closure.refresh_from_db()
        assert closure.status == DELETED
        assert (steady.deleted, flaky.deleted) == (2, 1)
        assert _events(user, "user.deleted") == 1
        # The request the new run had opened is orphaned: it will time out.
        orphan = ErasureRequest.objects.exclude(pk=old.request.pk).get()
        assert orphan.state == ErasureRequest.STATE_ERASING

    def test_the_orphaned_request_cannot_certify_the_closure(self, user, providers):
        closure = _due_closure(user)
        old = OldWorker(closure, providers)
        _during(providers[0], lambda: (old.save_status(), old.open_request()))
        _run_worker(closure)
        orphan = ErasureRequest.objects.exclude(pk=old.request.pk).get()
        AccountClosureRequest.objects.update(
            identity_erased_at=timezone.now(), local_erasure_done=True,
        )
        for owner in ("steady", "flaky"):
            gdpr_orchestrator.mark_section_erased(orphan.correlation_id, owner, "r")
        closure.refresh_from_db()
        assert closure.status == DELETING

    def test_a_stale_new_row_does_not_replace_the_old_correlation_id(self, user, providers):
        closure = _due_closure(user)
        stale = AccountClosureRequest.objects.get(pk=closure.pk)
        old = OldWorker(closure)
        old.save_status()
        gdpr_orchestrator.execute_deletion(stale)
        closure.refresh_from_db()
        assert closure.correlation_id == old.closure.correlation_id
        assert providers[0].anonymized == 0

    @pytest.mark.parametrize("opened", [True, False])
    def test_a_finished_erasure_reopened_by_an_old_worker_that_died(
        self, user, providers, opened,
    ):
        closure = _due_closure(user)
        old = OldWorker(closure)
        assert _run_worker(closure).status == DELETED
        old.save_status()
        if opened:
            old.open_request()
        process_expired_grace_periods()
        closure.refresh_from_db()
        assert (closure.status, closure.is_erasure_stuck) == (DELETING, False)

        ErasureRequest.objects.update(requested_at=timezone.now() - timedelta(hours=2))
        SEEN.clear()
        process_expired_grace_periods()
        closure.refresh_from_db()
        # Its receipts belong to the first request and the providers cannot
        # find the user any more: a human decides.
        assert closure.is_erasure_stuck
        assert closure.erasure_last_error == (
            "flaky:RegisteredAfterIdentityErased,steady:RegisteredAfterIdentityErased"
        )
        assert [p.deleted for p in providers] == [1, 1]
        assert SEEN == []


@pytest.mark.django_db
class TestRowInProgressInAnOldWorker:
    """(ii) A DELETING row without attempt data, and somebody working on it."""

    def test_a_young_one_is_left_alone(self, user, providers):
        closure = _due_closure(user)
        old = OldWorker(closure, providers)
        old.save_status()
        old.open_request(age=timedelta(minutes=55))
        process_expired_grace_periods()
        gdpr_orchestrator.execute_deletion(AccountClosureRequest.objects.get(pk=closure.pk))
        with pytest.raises(ValueError, match="erasure_running"):
            gdpr_orchestrator.redrive_closure(closure.pk)
        closure.refresh_from_db()
        assert (closure.erasure_attempts, closure.erasure_claim) == (0, "")

        old.finish()
        closure.refresh_from_db()
        assert closure.status == DELETED
        assert [p.deleted for p in providers] == [1, 1]
        assert _events(user, "user.deleted") == 1

    def test_past_the_guard_both_run(self, user, providers):
        """What the guard prevents, and what an old run over an hour long gets."""
        closure = _due_closure(user)
        old = OldWorker(closure, providers)
        old.save_status()
        old.open_request(age=timedelta(minutes=65))
        process_expired_grace_periods()
        closure.refresh_from_db()
        assert closure.status == DELETED
        old.finish()
        assert [p.deleted for p in providers] == [2, 2]
        assert _events(user, "user.deleted") == 2


@pytest.mark.django_db
class TestOldPodCancelsARunningErasure:
    """(iii) The worst one: the account comes back with part of its data gone."""

    def test_the_run_stops_at_its_next_claim_check(self, user, providers):
        steady, flaky = providers
        closure = _due_closure(user)
        _during(steady, lambda: old_cancel(closure))
        _run_worker(closure)

        assert closure.status == CANCELLED
        assert closure.deleted_at is None
        assert (steady.anonymized, steady.deleted) == (1, 1)  # gone
        assert (flaky.anonymized, flaky.deleted) == (1, 0)
        assert closure.identity_erased_at is None
        assert _events(user, "user.deleted") == 0
        user.refresh_from_db()
        assert user.is_active and not user.email.endswith("@deleted.invalid")

        _run_worker(closure)
        assert flaky.deleted == 0

        # Nor does the operator's re-drive ask the owners of an open account.
        ErasureRequest.objects.update(state=ErasureRequest.STATE_TIMEOUT)
        asked = _events(user, "gdpr.erasure.requested")
        call_command("gdpr_redrive_timeouts", stdout=StringIO())
        assert _events(user, "gdpr.erasure.requested") == asked
        closure.refresh_from_db()
        assert closure.erasure_stuck_at is None

    def test_a_cancel_overwritten_by_an_old_worker_is_not_erased(self, user, providers):
        """0.9.6 could turn a cancelled closure back into ``deleting``."""
        closure = _due_closure(user)
        old = OldWorker(closure)
        old_cancel(closure)
        old.save_status()
        process_expired_grace_periods()
        closure.refresh_from_db()
        assert closure.erasure_last_error == "UserActiveDuringErasure"
        assert [p.anonymized for p in providers] == [0, 0]

    @pytest.fixture
    def cancelled_then_suspended(self, user, providers):
        """The same row; later the user was suspended for another reason."""
        closure = _due_closure(user)
        old = OldWorker(closure)
        old_cancel(closure)
        old.save_status()
        lifecycle.set_active(user.pk, False)
        return closure

    def test_nor_when_the_user_is_inactive_again(
        self, user, providers, cancelled_then_suspended,
    ):
        closure = cancelled_then_suspended
        code, out = _command("--pending")
        assert code == 0 and "cancelled=yes" in out and "user=active" not in out

        process_expired_grace_periods()
        closure.refresh_from_db()
        assert closure.is_erasure_stuck
        assert closure.erasure_last_error == "CancelledDuringErasure"
        assert [p.anonymized for p in providers] == [0, 0]
        assert not ErasureRequest.objects.exists()

        with pytest.raises(CommandError, match="closure_cancelled"):
            _command("--redrive", str(closure.pk))
        code, out = _command("--redrive", str(closure.pk), "--erase-active-user")
        assert (code, "erased" in out) == (0, True)
        closure.refresh_from_db()
        assert (closure.status, closure.cancelled_at) == (DELETED, None)

    def test_nor_by_the_timeout_re_drive(self, user, providers, cancelled_then_suspended):
        closure = cancelled_then_suspended
        gdpr_orchestrator.request_erasure(
            "account", str(user.pk), closure=closure, correlation_id=str(uuid.uuid4()),
        )
        ErasureRequest.objects.update(state=ErasureRequest.STATE_TIMEOUT)
        SEEN.clear()
        call_command("gdpr_redrive_timeouts", stdout=StringIO())
        closure.refresh_from_db()
        assert closure.erasure_last_error == "CancelledDuringErasure"
        assert SEEN == []
        assert [p.anonymized for p in providers] == [0, 0]


@pytest.mark.django_db
class TestProcessingOffDuringTheRollout:
    """The same three meetings, with the new processes switched off."""

    @pytest.fixture(autouse=True)
    def _off(self, settings, providers):
        settings.STAPEL_GDPR = {**settings.STAPEL_GDPR, "ACCOUNT_CLOSURE_PROCESSING_ENABLED": False}
        self.settings = settings

    def _enable(self):
        self.settings.STAPEL_GDPR = {
            **self.settings.STAPEL_GDPR, "ACCOUNT_CLOSURE_PROCESSING_ENABLED": True,
        }

    def test_an_old_worker_is_the_only_one_erasing(self, user, providers):
        closure = _due_closure(user)
        old = OldWorker(closure, providers)
        process_expired_grace_periods()
        old.save_status()
        old.open_request(age=timedelta(hours=2))
        process_expired_grace_periods()
        old.finish()  # its last step, certifying, ran in a new process here
        assert [p.deleted for p in providers] == [1, 1]
        assert _events(user, "user.deleted") == 1
        assert ErasureRequest.objects.count() == 1

        self._enable()
        process_expired_grace_periods()
        closure.refresh_from_db()
        assert closure.status == DELETED
        assert [p.deleted for p in providers] == [1, 1]
        assert _events(user, "user.deleted") == 1

    def test_an_old_pod_cancels_an_untouched_account(self, user, providers):
        closure = _due_closure(user)
        process_expired_grace_periods()
        old_cancel(closure)
        self._enable()
        process_expired_grace_periods()
        closure.refresh_from_db()
        assert closure.status == CANCELLED
        assert [p.anonymized for p in providers] == [0, 0]

    def test_a_row_an_old_worker_died_on_is_resumed_after_the_guard(self, user, providers):
        closure = _due_closure(user)
        old = OldWorker(closure)
        old.save_status()
        old.open_request()
        self._enable()
        process_expired_grace_periods()
        assert providers[0].anonymized == 0
        ErasureRequest.objects.update(requested_at=timezone.now() - timedelta(hours=1, minutes=1))
        process_expired_grace_periods()
        closure.refresh_from_db()
        assert closure.status == DELETED


@pytest.mark.django_db
def test_the_listing_shows_a_row_of_the_previous_release(settings, user):
    settings.STAPEL_GDPR = gdpr_conf(DATA_OWNERS=["remote"], ACCOUNT_CLOSURE_PROCESSING_ENABLED=False)
    closure = _due_closure(user)
    OldWorker(closure).save_status()
    code, out = _command("--pending")
    assert code == 0
    assert f"closure={closure.pk} state=pending attempts=0" in out
