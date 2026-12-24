"""An account erasure that failed is retried until it completes or is stuck.

A provider raising during finalisation leaves the closure in DELETING. The
worker used to select GRACE rows only, so nothing ever ran it again.
"""
import logging
from datetime import timedelta
from io import StringIO

import pytest
from django.contrib.auth import get_user_model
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
    if backoff_over:
        AccountClosureRequest.objects.filter(
            pk=closure.pk, status=DELETING, erasure_stuck_at=None,
        ).update(erasure_next_attempt_at=timezone.now())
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

    def test_a_repeated_all_zero_receipt_does_not_replace_the_counts(self, settings, user):
        """An owner asked twice erases twice and finds nothing the second time.

        Same receipt id, zero counts: the first one is what was removed. It
        must survive a redelivery and the re-ask of another silent owner.
        """
        settings.STAPEL_GDPR = gdpr_conf(
            DATA_OWNERS=["remote", "silent"], DATA_OWNERS_VERSION="counts-1",
        )
        closure = _run_worker(_due_closure(user))

        def receipt(owner, rows):
            emit("gdpr.section.erased", {
                "owner": owner, "correlation_id": closure.correlation_id,
                "receipt_id": f"{owner}:r", "counts": {"rows": rows},
            })

        receipt("remote", 7)
        receipt("remote", 0)
        self._time_out(closure)
        _run_worker(closure)
        assert _events(user, "gdpr.erasure.requested") == 2
        receipt("remote", 0)
        receipt("silent", 1)
        receipt("remote", 0)
        closure.refresh_from_db()
        assert closure.status == DELETED
        assert closure.erasure.parts.get(owner="remote").counts == {"rows": 7}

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


class ByEmail(Provider):
    """Finds its rows the way real providers do: by the user's e-mail."""

    def __init__(self, section, store):
        super().__init__(section)
        self.store = store

    def delete(self, user_id):
        self.deleted += 1
        self.store.pop(get_user_model().objects.get(pk=user_id).email, None)


#: Not this module's name: core's provider bridge skips a provider whose app
#: already has a hand-written subscriber, and this module is one.
ByEmail.__module__ = "somelib.gdpr"

LATE = {"name": "late", "kind": "local"}


@pytest.mark.django_db
class TestLocalOwnerWithoutProvider:
    @pytest.fixture
    def late(self, user):
        provider = ByEmail("late", {user.email: "row"})
        yield provider
        if provider in gdpr_registry._providers:
            gdpr_registry._providers.remove(provider)

    def test_it_blocks_the_identity_erasure_until_registered(self, settings, user, late):
        settings.STAPEL_GDPR = gdpr_conf(DATA_OWNERS=[LATE], DATA_OWNERS_VERSION="late-1")
        closure = _run_worker(_due_closure(user))
        assert (closure.status, closure.erasure_attempts) == (DELETING, 1)
        assert closure.erasure_last_error == "late:NotRegistered"
        assert closure.identity_erased_at is None
        assert not closure.local_erasure_done
        assert _events(user, "user.deleted") == 0

        gdpr_registry.register(late)
        _run_worker(closure)
        assert closure.status == DELETED
        assert late.store == {}

    def test_it_counts_towards_the_cap(self, settings, user):
        settings.STAPEL_GDPR = gdpr_conf(
            DATA_OWNERS=[LATE], DATA_OWNERS_VERSION="late-1", ERASURE_MAX_ATTEMPTS=2,
        )
        email = user.email
        closure = _due_closure(user)
        for _ in range(2):
            _run_worker(closure)
        assert closure.is_erasure_stuck
        user.refresh_from_db()
        assert user.email == email

    @pytest.fixture
    def erased_before(self, settings, user):
        """Identity erased, one remote owner silent, `late` not known yet."""
        settings.STAPEL_GDPR = gdpr_conf(DATA_OWNERS=["remote"], DATA_OWNERS_VERSION="late-2")
        closure = _run_worker(_due_closure(user))
        assert closure.identity_erased_at is not None
        settings.STAPEL_GDPR = gdpr_conf(
            DATA_OWNERS=["remote", LATE], DATA_OWNERS_VERSION="late-3",
        )
        return closure

    @pytest.mark.parametrize("had_a_part", [True, False])
    def test_registered_after_the_identity_was_erased_it_is_never_run(
        self, user, late, erased_before, had_a_part,
    ):
        closure = erased_before
        if had_a_part:  # 0.9.6 erased the identity over an unregistered owner
            ErasurePart.objects.create(request=closure.erasure, owner="late", kind="local")
        gdpr_registry.register(late)
        asked = _events(user, "gdpr.erasure.requested")
        _run_worker(closure)

        assert closure.is_erasure_stuck
        assert closure.erasure_last_error == "late:RegisteredAfterIdentityErased"
        assert (late.deleted, list(late.store.values())) == (0, ["row"])
        assert _events(user, "gdpr.erasure.requested") == asked

        # The other owner's receipt does not certify it, nor does a re-drive.
        gdpr_orchestrator.mark_section_erased(closure.correlation_id, "remote", "r")
        assert _command("--redrive", str(closure.pk))[0] == 3
        closure.refresh_from_db()
        assert closure.is_erasure_stuck
        assert late.deleted == 0

        # The way out: erase that owner's rows by hand, then record it.
        gdpr_orchestrator.mark_section_erased(closure.correlation_id, "late", "manual:1")
        closure.refresh_from_db()
        assert closure.status == DELETED

    def test_a_receipt_before_the_next_run_does_not_certify_it(self, late, erased_before):
        gdpr_registry.register(late)
        gdpr_orchestrator.mark_section_erased(erased_before.correlation_id, "remote", "r")
        erased_before.refresh_from_db()
        assert erased_before.status == DELETING
        assert erased_before.unreceipted_owners == ["late"]

    def test_the_timeout_re_drive_does_not_reach_it_through_the_bridge(
        self, user, late, erased_before,
    ):
        erasure = erased_before.erasure
        erasure.parts.update(state=ErasurePart.STATE_TIMEOUT)
        ErasureRequest.objects.update(state=ErasureRequest.STATE_TIMEOUT)
        gdpr_registry.register(late)
        asked = _events(user, "gdpr.erasure.requested")
        out = StringIO()
        call_command("gdpr_redrive_timeouts", stdout=out)
        assert "blocked (see gdpr_stuck_erasures --pending): 1" in out.getvalue()
        assert _events(user, "gdpr.erasure.requested") == asked
        erased_before.refresh_from_db()
        assert erased_before.is_erasure_stuck

    def test_a_redelivered_request_yields_no_receipt(self, user, late, erased_before):
        """Core's bridge does run the provider then; its answer is refused."""
        gdpr_registry.register(late)
        erasure = erased_before.erasure
        ErasurePart.objects.create(request=erasure, owner="late", kind="local")
        emit("gdpr.erasure.requested", {
            "request_id": erasure.pk, "correlation_id": erasure.correlation_id,
            "subject_type": "account", "subject_key": str(user.pk),
        })
        assert late.deleted == 1
        assert list(late.store.values()) == ["row"]
        assert erasure.parts.get(owner="late").state == ErasurePart.STATE_PENDING


@pytest.mark.django_db
class TestUserDeletedOnce:
    @pytest.fixture(autouse=True)
    def _owners(self, settings, providers):
        settings.STAPEL_GDPR = gdpr_conf(
            DATA_OWNERS=["steady", "flaky", "remote"], DATA_OWNERS_VERSION="once-1",
        )
        self.flaky = providers[1]

    def _time_out(self, closure):
        ErasurePart.objects.filter(request__closure=closure).exclude(
            state=ErasurePart.STATE_DONE,
        ).update(deadline=timezone.now() - timedelta(minutes=1))
        sweep_deletion_deadlines()

    def test_re_ask_cycles(self, user):
        closure = _run_worker(_due_closure(user))
        for _ in range(3):
            self._time_out(closure)
            _run_worker(closure)
        assert _events(user, "gdpr.erasure.requested") == 4
        assert _events(user, "user.deleted") == 1

        # The operator's command is what reaches a `user.deleted`-only owner.
        self._time_out(closure)
        call_command("gdpr_redrive_timeouts", stdout=StringIO())
        assert _events(user, "gdpr.erasure.requested") == 5
        assert _events(user, "user.deleted") == 2
        call_command("gdpr_redrive_timeouts", stdout=StringIO())
        assert _events(user, "user.deleted") == 2

    def test_local_work_completing_while_the_request_is_timed_out(self, user):
        self.flaky.failures = 1
        closure = _run_worker(_due_closure(user))
        self._time_out(closure)
        assert closure.erasure.state == ErasureRequest.STATE_TIMEOUT
        assert _events(user, "user.deleted") == 0

        _run_worker(closure)
        assert closure.local_erasure_done
        assert closure.erasure.state == ErasureRequest.STATE_ERASING
        assert _events(user, "gdpr.erasure.requested") == 2
        assert _events(user, "user.deleted") == 1

    def test_the_command_finishing_the_local_work_emits_it_once(self, user):
        self.flaky.failures = 1
        closure = _run_worker(_due_closure(user))
        self._time_out(closure)
        call_command("gdpr_redrive_timeouts", stdout=StringIO())
        closure.refresh_from_db()
        assert closure.local_erasure_done
        assert _events(user, "user.deleted") == 1


@pytest.fixture
def twice(monkeypatch):
    """A library that registers a provider AND a comm owner under one name."""
    from stapel_core.comm import action_registry
    from stapel_core.gdpr import register_gdpr_owner
    from stapel_core.gdpr.owners import _reset_gdpr_owners

    monkeypatch.setattr(action_registry, "_subscribers", {
        name: list(handlers) for name, handlers in action_registry._subscribers.items()
    })
    provider, asked = Provider("twice"), []

    def erase(subject_type, subject_key, workspace_id):
        asked.append(subject_key)
        return {"rows": 0}

    gdpr_registry.register(provider)
    register_gdpr_owner("twice", ("account",), erase)
    yield asked
    gdpr_registry._providers.remove(provider)
    _reset_gdpr_owners()


@pytest.mark.django_db
def test_a_receipt_repeated_after_the_identity_is_gone_is_not_an_error(
    settings, user, twice, caplog,
):
    """Its answer to `user.deleted` comes last, about a part long done."""
    settings.STAPEL_GDPR = gdpr_conf(DATA_OWNERS=["twice"], DATA_OWNERS_VERSION="twice-1")
    with caplog.at_level(logging.DEBUG):
        closure = _run_worker(_due_closure(user))
    assert closure.status == DELETED
    assert twice == [str(user.pk)] * 2
    assert "already done or unknown" in caplog.text
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []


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

    @pytest.mark.parametrize("a_fails", [False, True])
    def test_a_run_overtaken_after_its_claim_expired(self, user, providers, a_fails):
        """A is still inside a provider when its claim runs out; B finishes."""
        steady, flaky = providers
        closure = _due_closure(user)
        original = steady.delete

        def delete(user_id):
            steady.delete = original
            AccountClosureRequest.objects.filter(pk=closure.pk).update(
                erasure_next_attempt_at=timezone.now() - timedelta(seconds=1),
            )
            process_expired_grace_periods()  # B
            assert AccountClosureRequest.objects.get(pk=closure.pk).status == DELETED
            if a_fails:
                raise RuntimeError("late failure of the overtaken run")
            original(user_id)

        steady.delete = delete
        _run_worker(closure)
        assert closure.status == DELETED
        assert (closure.erasure_last_error, closure.erasure_stuck_at) == ("", None)
        assert flaky.deleted == 1
        assert ErasureRequest.objects.filter(closure=closure).count() == 1
        assert _events(user, "user.deleted") == 1

    def test_a_cancellation_after_the_claim_is_refused(self, user, providers):
        steady, flaky = providers
        closure = _due_closure(user)
        original = steady.delete

        def delete(user_id):
            with pytest.raises(ValueError, match="no_active_closure"):
                gdpr_orchestrator.cancel_closure(user.pk)
            original(user_id)

        steady.delete = delete
        _run_worker(closure)
        assert closure.status == DELETED
        user.refresh_from_db()
        assert user.is_active is False

    def test_a_cancellation_before_the_claim_wins(self, user, providers, monkeypatch):
        """The worker has read the row; its conditional UPDATE matches nothing."""
        closure = _due_closure(user)
        claim, results = gdpr_orchestrator._claim_closure, []

        def cancelled_first(row, registry):
            gdpr_orchestrator.cancel_closure(user.pk)
            results.append(claim(row, registry))
            return results[-1]

        monkeypatch.setattr(gdpr_orchestrator, "_claim_closure", cancelled_first)
        _run_worker(closure)
        assert results == [None]
        assert closure.status == AccountClosureRequest.STATUS_CANCELLED
        assert [p.anonymized for p in providers] == [0, 0]
        assert not ErasureRequest.objects.exists()
        user.refresh_from_db()
        assert user.is_active and not user.email.endswith("@deleted.invalid")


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
        gdpr_orchestrator.cancel_closure(user.pk)
        with pytest.raises(CommandError, match="not_deleting"):
            _command("--redrive", str(closure.pk))

        closure = _due_closure(user)
        providers[1].failures = 1
        _run_worker(closure)
        LegalHold.objects.create(user_id=user.pk, reason="litigation")
        with pytest.raises(CommandError, match="legal_hold"):
            _command("--redrive", str(closure.pk))

    def test_an_erased_closure_is_not_re_driven(self, user, providers):
        closure = _run_worker(_due_closure(user))
        assert closure.status == DELETED
        with pytest.raises(CommandError, match="not_deleting"):
            _command("--redrive", str(closure.pk))
        assert [p.deleted for p in providers] == [1, 1]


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
    # Its column goes first: SQLite rebuilds the table from the older state.
    later = loader.get_migration("gdpr", "0010_closure_identity_placeholder")
    before_later = loader.project_state([("gdpr", "0009_mirror_receipts")])
    table = AccountClosureRequest._meta.db_table

    def columns():
        with connection.cursor() as cursor:
            described = connection.introspection.get_table_description(cursor, table)
        return {c.name for c in described}

    closure = _due_closure(user)
    AccountClosureRequest.objects.filter(pk=closure.pk).update(status=DELETING)
    current = columns()

    with connection.schema_editor() as editor:
        later.unapply(before_later.clone(), editor)
    assert current - columns() == {"identity_placeholder"}
    with connection.schema_editor() as editor:
        migration.unapply(before.clone(), editor)
    assert {c for c in current if c.startswith("erasure_")} | {
        "issuer_unconfirmed", "identity_placeholder",
    } == current - columns()
    with connection.schema_editor() as editor:
        migration.apply(before.clone(), editor)
    with connection.schema_editor() as editor:
        later.apply(before_later.clone(), editor)
    assert columns() == current

    process_expired_grace_periods()
    closure.refresh_from_db()
    assert closure.status == DELETED
