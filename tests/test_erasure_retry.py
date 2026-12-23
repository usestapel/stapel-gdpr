"""An account erasure that failed is retried until it completes or is stuck.

A provider raising during finalisation leaves the closure in DELETING. The
worker used to select GRACE rows only, so nothing ever ran it again.
"""
import logging
from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import CommandError, call_command
from django.utils import timezone

from stapel_core.comm import emit, subscribe_action
from stapel_core.gdpr import GDPRProvider, gdpr_registry

from stapel_gdpr.models import (
    AccountClosureRequest,
    ErasurePart,
    ErasureRequest,
    LegalHold,
)
from stapel_gdpr.orchestrator import gdpr_orchestrator
from stapel_gdpr.tasks import process_expired_grace_periods, sweep_deletion_deadlines
from tests.support import gdpr_conf

DELETING = AccountClosureRequest.STATUS_DELETING
DELETED = AccountClosureRequest.STATUS_DELETED

#: Deliveries this module's subscribers saw, and what they are told to do.
#: One subscriber for the module: the comm registry has no unsubscribe.
SEEN: list[tuple[str, str]] = []
ANSWERING: set[str] = set()
RAISING: list[Exception] = []


def _on_requested(event):
    SEEN.append((event.event_type, event.payload["subject_key"]))
    if RAISING:
        raise RAISING.pop(0)
    for owner in sorted(ANSWERING):
        emit("gdpr.section.erased", {
            "owner": owner, "correlation_id": event.payload["correlation_id"],
            "receipt_id": f"{owner}:r",
        })


def _on_deleted(event):
    SEEN.append((event.event_type, event.payload["user_id"]))


subscribe_action("gdpr.erasure.requested", _on_requested)
subscribe_action("user.deleted", _on_deleted)


def _events(user, name):
    return SEEN.count((name, str(user.pk)))


class Provider(GDPRProvider):
    def __init__(self, section, failures=0):
        self.section = section
        self.failures = failures
        self.anonymized = 0
        self.deleted = 0

    def export(self, user_id):
        return {}

    def anonymize(self, user_id):
        self.anonymized += 1

    def delete(self, user_id):
        if self.failures:
            self.failures -= 1
            raise RuntimeError(f"row of {user_id} at person@example.com is locked")
        self.deleted += 1


@pytest.fixture(autouse=True)
def _reset():
    SEEN.clear()
    ANSWERING.clear()
    RAISING.clear()


@pytest.fixture
def providers(settings):
    """``steady`` always succeeds; ``flaky`` fails as many times as it is told."""
    settings.STAPEL_GDPR = gdpr_conf(
        DATA_OWNERS=["steady", "flaky"], DATA_OWNERS_VERSION="retry-1",
    )
    pair = Provider("steady"), Provider("flaky")
    for provider in pair:
        gdpr_registry.register(provider)
    yield pair
    for provider in pair:
        gdpr_registry._providers.remove(provider)


def _due_closure(user):
    closure = gdpr_orchestrator.initiate_closure(user.pk)
    AccountClosureRequest.objects.filter(pk=closure.pk).update(
        grace_ends_at=timezone.now() - timedelta(hours=2),
    )
    closure.refresh_from_db()
    return closure


def _run_worker(closure, *, backoff_over=True):
    """One worker run; by default as if the closure's next attempt were due."""
    if backoff_over and hasattr(closure, "erasure_next_attempt_at"):
        AccountClosureRequest.objects.filter(pk=closure.pk).update(
            erasure_next_attempt_at=None,
        )
    process_expired_grace_periods()
    closure.refresh_from_db()
    return closure


def _command(*args):
    """(exit code, output) of ``gdpr_stuck_erasures``."""
    out = StringIO()
    try:
        call_command("gdpr_stuck_erasures", *args, stdout=out)
    except SystemExit as e:
        return e.code, out.getvalue()
    return 0, out.getvalue()


@pytest.fixture
def gauges():
    from stapel_core.observability import metrics
    from stapel_core.observability.backends import MetricsBackend

    class Recorder(MetricsBackend):
        def __init__(self):
            self.values = {}

        def _key(self, name, labels):
            return name[name.index("gdpr_"):] if "gdpr_" in name else name, tuple(
                sorted((labels or {}).values())
            )

        def counter(self, name, value=1.0, labels=None, **kwargs):
            key = self._key(name, labels)
            self.values[key] = self.values.get(key, 0) + value

        def gauge(self, name, value, labels=None, **kwargs):
            self.values[self._key(name, labels)] = value

        def histogram(self, name, value, labels=None, **kwargs):
            pass

    recorder = Recorder()
    metrics.set_backend(recorder)
    yield recorder.values
    metrics.set_backend(None)


@pytest.mark.django_db
class TestRetry:
    def test_a_provider_that_raises_once_is_retried_to_completion(self, user, providers):
        steady, flaky = providers
        flaky.failures = 1
        closure = _run_worker(_due_closure(user))
        assert closure.status == DELETING
        assert closure.identity_erased_at is None

        _run_worker(closure)

        assert closure.status == DELETED
        assert closure.identity_erased_at is not None
        user.refresh_from_db()
        assert user.email.endswith("@deleted.invalid")
        assert _events(user, "gdpr.erasure.requested") == 1
        assert _events(user, "user.deleted") == 1
        erasure = ErasureRequest.objects.get(closure=closure)
        assert erasure.state == ErasureRequest.STATE_DELETED
        assert erasure.parts.filter(state=ErasurePart.STATE_DONE).count() == 2

    def test_a_provider_with_a_receipt_is_not_run_again(self, user, providers):
        steady, flaky = providers
        flaky.failures = 1
        closure = _run_worker(_due_closure(user))
        receipt = closure.erasure.parts.get(owner="steady").receipt_id
        assert receipt

        _run_worker(closure)

        assert closure.status == DELETED
        assert (steady.anonymized, steady.deleted) == (1, 1)
        assert (flaky.anonymized, flaky.deleted) == (2, 1)
        assert closure.erasure.parts.get(owner="steady").receipt_id == receipt

    def test_a_subscriber_that_raises_in_process_is_retried(self, user, providers):
        """Without an outbox the announcement itself fails, request row included."""
        RAISING.append(ValueError("person@example.com"))
        closure = _run_worker(_due_closure(user))
        assert closure.status == DELETING
        assert not ErasureRequest.objects.exists()

        _run_worker(closure)
        assert closure.status == DELETED

    def test_a_deleting_row_left_by_the_previous_release_is_picked_up(self, user, providers):
        """Shape of the row the old code left: no attempt data at all."""
        closure = _due_closure(user)
        AccountClosureRequest.objects.filter(pk=closure.pk).update(
            status=DELETING, correlation_id="11111111-2222-4333-8444-555555555555",
        )
        process_expired_grace_periods()
        closure.refresh_from_db()
        assert closure.status == DELETED

    def test_a_certified_request_with_an_open_closure_is_closed(self, user, providers):
        """The previous release wrote the two rows separately."""
        closure = _run_worker(_due_closure(user))
        completed_at = closure.deleted_at
        AccountClosureRequest.objects.filter(pk=closure.pk).update(
            status=DELETING, deleted_at=None,
        )
        _run_worker(closure)
        assert closure.status == DELETED
        assert closure.deleted_at == completed_at
        assert _events(user, "user.deleted") == 1


@pytest.mark.django_db
class TestBounds:
    def test_backoff_doubles_and_is_respected(self, user, providers):
        _, flaky = providers
        flaky.failures = 99
        closure = _run_worker(_due_closure(user))
        assert closure.erasure_attempts == 1
        first = closure.erasure_next_attempt_at - timezone.now()
        assert timedelta(minutes=14) < first <= timedelta(minutes=15)

        _run_worker(closure, backoff_over=False)
        assert closure.erasure_attempts == 1

        _run_worker(closure)
        second = closure.erasure_next_attempt_at - timezone.now()
        assert closure.erasure_attempts == 2
        assert timedelta(minutes=29) < second <= timedelta(minutes=30)

    def test_exhausted_attempts_are_stuck_visible_and_not_erased(
        self, settings, user, providers, gauges, caplog,
    ):
        settings.STAPEL_GDPR = {**settings.STAPEL_GDPR, "ERASURE_MAX_ATTEMPTS": 3}
        _, flaky = providers
        flaky.failures = 99
        closure = _due_closure(user)
        email = user.email
        with caplog.at_level(logging.INFO):
            for _ in range(3):
                assert not closure.is_erasure_stuck
                _run_worker(closure)

        assert closure.is_erasure_stuck
        assert closure.status == DELETING
        assert closure.deleted_at is None and closure.identity_erased_at is None
        assert closure.erasure_last_error == "flaky:RuntimeError"
        user.refresh_from_db()
        assert user.email == email

        assert gauges["gdpr_closure_erasures", ("stuck",)] == 1
        assert gauges["gdpr_closure_erasures", ("pending",)] == 0
        assert gauges["gdpr_closure_erasure_oldest_age_seconds", ("stuck",)] >= 7200
        assert gauges["gdpr_closure_erasure_failures_total", ("flaky",)] == 3

        failures = [r.getMessage() for r in caplog.records if "attempt failed" in r.getMessage()]
        assert len(failures) == 3
        assert all("provider=flaky" in m and "RuntimeError" in m for m in failures)
        assert "person@example.com" not in caplog.text

        # Nothing runs it any more, and it is not dropped either.
        _run_worker(closure)
        assert closure.erasure_attempts == 3
        assert closure.is_erasure_stuck

        code, out = _command()
        assert code == 3
        assert f"closure={closure.pk} state=stuck attempts=3" in out
        assert "flaky:RuntimeError" in out
        assert str(user.pk) not in out

    def test_a_run_that_died_uses_up_its_attempt(self, settings, user, providers):
        settings.STAPEL_GDPR = {**settings.STAPEL_GDPR, "ERASURE_MAX_ATTEMPTS": 2}
        closure = _due_closure(user)
        AccountClosureRequest.objects.filter(pk=closure.pk).update(
            status=DELETING, erasure_attempts=2, erasure_claim="dead-run",
            erasure_next_attempt_at=timezone.now() - timedelta(minutes=1),
        )
        _run_worker(closure, backoff_over=False)
        assert closure.is_erasure_stuck
        assert closure.erasure_last_error == "interrupted"

    def test_a_dead_runs_claim_expires(self, user, providers):
        closure = _due_closure(user)
        AccountClosureRequest.objects.filter(pk=closure.pk).update(
            status=DELETING, erasure_attempts=1, erasure_claim="dead-run",
            erasure_next_attempt_at=timezone.now() - timedelta(minutes=1),
        )
        _run_worker(closure, backoff_over=False)
        assert closure.status == DELETED

    def test_a_legal_hold_pauses_the_retry_without_spending_attempts(self, user, providers):
        _, flaky = providers
        flaky.failures = 1
        closure = _run_worker(_due_closure(user))
        hold = LegalHold.objects.create(user_id=user.pk, reason="litigation")
        _run_worker(closure)
        assert (closure.status, closure.erasure_attempts) == (DELETING, 1)

        hold.released_at = timezone.now()
        hold.save()
        assert _run_worker(closure).status == DELETED

    def test_gauges_exist_at_zero(self, db, gauges):
        process_expired_grace_periods()
        assert gauges["gdpr_closure_erasures", ("stuck",)] == 0
        assert gauges["gdpr_closure_erasures", ("pending",)] == 0


@pytest.mark.django_db
class TestRemoteOwners:
    @pytest.fixture(autouse=True)
    def _owners(self, settings):
        settings.STAPEL_GDPR = gdpr_conf(
            DATA_OWNERS=["remote"], DATA_OWNERS_VERSION="retry-2", ERASURE_MAX_ATTEMPTS=2,
        )

    def _time_out(self, closure):
        ErasurePart.objects.filter(request__closure=closure).exclude(
            state=ErasurePart.STATE_DONE,
        ).update(deadline=timezone.now() - timedelta(minutes=1))
        assert sweep_deletion_deadlines() == 1

    def test_waiting_for_a_receipt_costs_no_attempt(self, user):
        closure = _run_worker(_due_closure(user))
        for _ in range(4):
            _run_worker(closure)
        assert closure.status == DELETING
        assert closure.erasure_attempts == 0
        assert closure.erasure_next_attempt_at > timezone.now() + timedelta(hours=23)
        assert _events(user, "gdpr.erasure.requested") == 1
        assert _events(user, "user.deleted") == 1

    def test_a_silent_owner_is_asked_again(self, user):
        closure = _run_worker(_due_closure(user))
        self._time_out(closure)
        ANSWERING.add("remote")
        _run_worker(closure)
        assert closure.status == DELETED

    def test_an_owner_silent_to_the_cap_is_stuck_and_re_drivable(self, user):
        closure = _run_worker(_due_closure(user))
        for attempt in (1, 2):
            self._time_out(closure)
            _run_worker(closure)
            assert closure.erasure_attempts == attempt
        self._time_out(closure)
        _run_worker(closure)
        assert closure.is_erasure_stuck
        assert closure.erasure_last_error == "remote:Timeout"

        code, out = _command("--redrive", str(closure.pk))
        assert (code, "awaiting receipts" in out) == (0, True)
        # A receipt finalizes it whatever the retry state says.
        gdpr_orchestrator.mark_section_erased(closure.correlation_id, "remote", "late")
        closure.refresh_from_db()
        assert closure.status == DELETED
        assert closure.erasure_stuck_at is None

    def test_an_uncertifiable_inventory_ends_up_stuck(self, user):
        """Every receipt is in, but a provider nobody declared blocks DELETED."""
        ANSWERING.add("remote")
        stray = Provider("stray")
        gdpr_registry.register(stray)
        try:
            closure = _due_closure(user)
            for _ in range(3):
                _run_worker(closure)
            assert closure.is_erasure_stuck
            assert closure.erasure_last_error == "registry:NotCertifiable"
        finally:
            gdpr_registry._providers.remove(stray)
        code, out = _command("--redrive", str(closure.pk))
        assert (code, "erased" in out) == (0, True)

    def test_a_local_owner_registered_late_still_runs(self, settings, user):
        settings.STAPEL_GDPR = gdpr_conf(
            DATA_OWNERS=[{"name": "late", "kind": "local"}], DATA_OWNERS_VERSION="retry-3",
        )
        closure = _run_worker(_due_closure(user))
        assert closure.status == DELETING
        late = Provider("late")
        gdpr_registry.register(late)
        try:
            _run_worker(closure)
        finally:
            gdpr_registry._providers.remove(late)
        assert late.deleted == 1
        assert closure.status == DELETED


@pytest.mark.django_db
class TestSingleRun:
    def test_a_closure_being_erased_is_not_started_again(self, user, providers):
        """A second worker, mid-run: same table, same moment, no second run."""
        steady, flaky = providers
        closure = _due_closure(user)
        original = flaky.delete

        def delete(user_id):
            other = AccountClosureRequest.objects.get(pk=closure.pk)
            process_expired_grace_periods()
            gdpr_orchestrator.execute_deletion(other)
            with pytest.raises(ValueError, match="erasure_running"):
                gdpr_orchestrator.redrive_closure(closure.pk)
            original(user_id)

        flaky.delete = delete
        _run_worker(closure)
        assert closure.status == DELETED
        assert (steady.deleted, flaky.deleted) == (1, 1)
        assert _events(user, "user.deleted") == 1

    def test_a_row_read_before_another_run_finished_is_not_run(self, user, providers):
        _, flaky = providers
        flaky.failures = 9
        closure = _due_closure(user)
        stale = AccountClosureRequest.objects.get(pk=closure.pk)
        _run_worker(closure)
        gdpr_orchestrator.execute_deletion(stale)
        assert flaky.failures == 8

    def test_a_cancelled_closure_is_not_erased_through_a_stale_row(self, user, providers):
        steady, _ = providers
        closure = _due_closure(user)
        gdpr_orchestrator.cancel_closure(user.pk)
        gdpr_orchestrator.execute_deletion(closure)
        assert closure.status == AccountClosureRequest.STATUS_CANCELLED
        assert steady.deleted == 0

    def test_a_run_whose_claim_was_taken_over_stops(self, user, providers):
        steady, flaky = providers
        closure = _due_closure(user)
        original = steady.delete

        def delete(user_id):
            original(user_id)
            AccountClosureRequest.objects.filter(pk=closure.pk).update(erasure_claim="other")

        steady.delete = delete
        _run_worker(closure)
        assert flaky.deleted == 0
        assert closure.status == DELETING
        assert closure.erasure_claim == "other"


@pytest.mark.django_db
class TestCommand:
    def test_nothing_stuck(self):
        assert _command() == (0, "stuck erasures: 0\n")

    def test_pending_lists_but_does_not_alarm(self, user, providers):
        providers[1].failures = 1
        closure = _run_worker(_due_closure(user))
        code, out = _command("--pending")
        assert code == 0
        assert f"closure={closure.pk} state=pending attempts=1" in out
        assert "stuck erasures: 0" in out

    def test_redrive_failing_again_then_succeeding(self, settings, user, providers):
        settings.STAPEL_GDPR = {**settings.STAPEL_GDPR, "ERASURE_MAX_ATTEMPTS": 1}
        steady, flaky = providers
        flaky.failures = 2
        closure = _run_worker(_due_closure(user))
        assert closure.is_erasure_stuck

        code, out = _command("--redrive", str(closure.pk))
        assert (code, "state=stuck" in out) == (3, True)
        code, out = _command("--redrive", str(closure.pk))
        assert (code, out) == (0, f"closure {closure.pk}: erased\n")
        assert steady.deleted == 1

    def test_refusals(self, user, providers):
        with pytest.raises(CommandError, match="unknown_closure"):
            _command("--redrive", "999999")
        closure = _due_closure(user)
        with pytest.raises(CommandError, match="not_deleting"):
            _command("--redrive", str(closure.pk))
        providers[1].failures = 1
        _run_worker(closure)
        LegalHold.objects.create(user_id=user.pk, reason="litigation")
        with pytest.raises(CommandError, match="legal_hold"):
            _command("--redrive", str(closure.pk))


@pytest.mark.django_db(transaction=True)
def test_the_migration_reverses_and_leaves_a_deleting_row_due(settings, user, providers):
    """Old schema with a row stuck in DELETING -> upgrade -> the worker runs it."""
    from django.db import connection
    from django.db.migrations.loader import MigrationLoader

    settings.MIGRATION_MODULES = {
        name: None for name in ("users", "auth", "contenttypes", "admin", "sessions")
    }
    loader = MigrationLoader(connection)
    migration = loader.get_migration("gdpr", "0008_closure_erasure_retry")
    before = loader.project_state([("gdpr", "0007_export_cleanup_pending")])
    table = AccountClosureRequest._meta.db_table

    def columns():
        with connection.cursor() as cursor:
            described = connection.introspection.get_table_description(cursor, table)
        return {c.name for c in described}

    closure = _due_closure(user)
    AccountClosureRequest.objects.filter(pk=closure.pk).update(status=DELETING)
    current = columns()

    with connection.schema_editor() as editor:
        migration.unapply(before.clone(), editor)
    assert {c for c in current if c.startswith("erasure_")} == current - columns()
    with connection.schema_editor() as editor:
        migration.apply(before.clone(), editor)
    assert columns() == current

    process_expired_grace_periods()
    closure.refresh_from_db()
    assert closure.status == DELETED
