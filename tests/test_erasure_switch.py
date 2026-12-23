# ruff: noqa: F811 - fixtures are imported by name
"""What stops an automatic erasure: the switch, an active user, the batch size."""
import logging
from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import CommandError, call_command
from django.utils import timezone

from stapel_gdpr import checks, lifecycle, orchestrator
from stapel_gdpr.models import AccountClosureRequest, ErasurePart, ErasureRequest, LegalHold
from stapel_gdpr.orchestrator import gdpr_orchestrator
from stapel_gdpr.tasks import process_expired_grace_periods, sweep_deletion_deadlines
from tests.support import gdpr_conf, revoked_users
from tests.test_erasure_retry import (  # noqa: F401 - fixtures
    ANSWERING,
    DELETED,
    DELETING,
    SEEN,
    _command,
    _due_closure,
    _events,
    _reset,
    _run_worker,
    gauges,
    providers,
)

from tests.test_erasure_stuck_signal import STUCK

GRACE = AccountClosureRequest.STATUS_GRACE


@pytest.fixture
def switch(settings, monkeypatch):
    def _switch(on):
        monkeypatch.setattr(orchestrator, "_disabled_logged_at", None)
        monkeypatch.setattr(orchestrator, "_unrecognised_logged", set())
        settings.STAPEL_GDPR = {**settings.STAPEL_GDPR, "ACCOUNT_CLOSURE_PROCESSING_ENABLED": on}
    return _switch


@pytest.mark.django_db
class TestSwitch:
    def test_off_nothing_is_claimed_erased_or_emitted(
        self, user, providers, switch, caplog, gauges,
    ):
        closure = _due_closure(user)
        SEEN.clear()
        before = AccountClosureRequest.objects.filter(pk=closure.pk).values().get()
        switch(False)
        with caplog.at_level(logging.WARNING):
            process_expired_grace_periods()
            process_expired_grace_periods()
            gdpr_orchestrator.execute_deletion(closure)
        assert AccountClosureRequest.objects.filter(pk=closure.pk).values().get() == before
        assert [p.anonymized for p in providers] == [0, 0]
        assert SEEN == []
        assert not ErasureRequest.objects.exists()
        assert caplog.text.count("GDPR erasure run skipped") == 1
        assert gauges["gdpr_account_closure_processing_enabled", ()] == 0

        switch(True)
        assert _run_worker(closure).status == DELETED
        assert gauges["gdpr_account_closure_processing_enabled", ()] == 1

    def test_off_a_due_retry_waits_and_a_re_drive_is_refused(self, user, providers, switch):
        providers[1].failures = 1
        closure = _run_worker(_due_closure(user))
        switch(False)
        _run_worker(closure)
        assert (closure.status, closure.erasure_attempts) == (DELETING, 1)
        with pytest.raises(CommandError, match="closure_processing_disabled"):
            _command("--redrive", str(closure.pk))
        with pytest.raises(CommandError, match="closure_processing_disabled"):
            call_command("gdpr_redrive_timeouts", stdout=StringIO())
        with pytest.raises(ValueError, match="closure_processing_disabled"):
            gdpr_orchestrator.redrive_timed_out(1)
        assert (
            "account closure processing: disabled (as read by this command; "
            "running workers keep the value they started with)"
        ) in _command("--pending")[1]

        switch(True)
        assert _run_worker(closure).status == DELETED

    @pytest.mark.parametrize("stuck", [False, True])
    def test_off_receipts_are_stored_and_certified_after_enabling(
        self, settings, user, switch, stuck,
    ):
        settings.STAPEL_GDPR = gdpr_conf(DATA_OWNERS=["remote"], DATA_OWNERS_VERSION="sw-1")
        closure = _run_worker(_due_closure(user))
        if stuck:
            AccountClosureRequest.objects.update(
                erasure_stuck_at=timezone.now(), erasure_attempts=10,
                erasure_next_attempt_at=None,
            )
        switch(False)
        gdpr_orchestrator.mark_section_erased(closure.correlation_id, "remote", "r-1")
        closure.refresh_from_db()
        assert closure.status == DELETING
        assert closure.erasure.parts.get().receipt_id == "r-1"

        switch(True)
        process_expired_grace_periods()
        closure.refresh_from_db()
        assert closure.status == DELETED

    def test_off_silent_owners_are_not_asked_again(self, settings, user, switch):
        settings.STAPEL_GDPR = gdpr_conf(DATA_OWNERS=["remote"], DATA_OWNERS_VERSION="sw-2")
        closure = _run_worker(_due_closure(user))
        ErasurePart.objects.update(deadline=timezone.now() - timedelta(minutes=1))
        switch(False)
        sweep_deletion_deadlines()
        _run_worker(closure)
        assert _events(user, "gdpr.erasure.requested") == 1

        ANSWERING.add("remote")
        switch(True)
        assert _run_worker(closure).status == DELETED

    def test_off_a_closure_can_still_be_cancelled(self, user, providers, switch):
        closure = _due_closure(user)
        switch(False)
        gdpr_orchestrator.cancel_closure(user.pk)
        switch(True)
        assert _run_worker(closure).status == AccountClosureRequest.STATUS_CANCELLED

    def test_the_check_reports_it(self, settings, switch):
        assert checks.check_closure_processing_enabled() == []
        switch(False)
        assert [c.id for c in checks.check_closure_processing_enabled()] == ["gdpr.W017"]

    @pytest.fixture(params=["env", "settings"])
    def set_raw(self, request, settings, monkeypatch, switch):
        from stapel_gdpr.conf import gdpr_settings

        def _set(raw):
            if request.param == "settings":
                switch(raw)
            else:
                switch(True)
                settings.STAPEL_GDPR = gdpr_conf()
                monkeypatch.setenv("ACCOUNT_CLOSURE_PROCESSING_ENABLED", raw)
            gdpr_settings.reload()

        yield _set
        monkeypatch.undo()
        gdpr_settings.reload()

    @pytest.mark.parametrize("raw, enabled", [
        *[(w, True) for w in ("1", "true", "yes", "on", "True", " ON ")],
        *[(w, False) for w in ("0", "false", "no", "off", "False", " OFF ")],
    ])
    def test_words(self, set_raw, raw, enabled, caplog):
        set_raw(raw)
        assert orchestrator.closure_processing_enabled() is enabled
        ids = [c.id for c in checks.check_closure_processing_enabled()]
        assert ids == ([] if enabled else ["gdpr.W017"])
        assert caplog.records == []

    @pytest.mark.parametrize("raw", ["flase", "", "  ", "2"])
    def test_anything_else_is_off_and_said_once(self, set_raw, raw, caplog):
        set_raw(raw)
        assert orchestrator.closure_processing_enabled() is False
        assert orchestrator.closure_processing_enabled() is False
        assert [c.id for c in checks.check_closure_processing_enabled()] == ["gdpr.E019"]
        (record,) = caplog.records
        assert record.levelno == logging.ERROR
        assert "is not a boolean" in record.getMessage()

    def test_none_in_the_settings_is_off(self, switch):
        switch(None)
        assert orchestrator.closure_processing_enabled() is False
        assert [c.id for c in checks.check_closure_processing_enabled()] == ["gdpr.E019"]

    def test_unset_is_on(self, settings, monkeypatch):
        settings.STAPEL_GDPR = gdpr_conf()
        monkeypatch.delenv("ACCOUNT_CLOSURE_PROCESSING_ENABLED", raising=False)
        assert orchestrator.closure_processing_enabled() is True


@pytest.mark.django_db
class TestActiveUser:
    """Somebody reopened the account by hand while it was being erased."""

    @pytest.fixture
    def reopened(self, user, providers):
        providers[1].failures = 1
        closure = _run_worker(_due_closure(user))
        user.refresh_from_db()
        user.is_active = True
        user.save()
        return closure

    def test_the_worker_stops_and_calls_a_human(self, user, providers, reopened):
        code, out = _command("--pending")
        assert code == 0 and "state=pending" in out and "user=active" in out

        runs = [p.anonymized for p in providers]
        _run_worker(reopened)
        assert reopened.is_erasure_stuck
        assert reopened.erasure_last_error == "UserActiveDuringErasure"
        assert reopened.erasure_attempts == 1
        assert [p.anonymized for p in providers] == runs
        user.refresh_from_db()
        assert user.is_active and not user.email.endswith("@deleted.invalid")

    def test_a_row_of_the_previous_release(self, user, providers):
        closure = _due_closure(user)
        AccountClosureRequest.objects.update(status=DELETING)
        type(user).objects.update(is_active=True)
        process_expired_grace_periods()
        closure.refresh_from_db()
        assert closure.erasure_last_error == "UserActiveDuringErasure"
        assert not ErasureRequest.objects.exists()

    def test_a_re_drive_needs_the_explicit_flag(self, user, providers, reopened):
        _run_worker(reopened)
        with pytest.raises(CommandError, match="user_active"):
            _command("--redrive", str(reopened.pk))
        reopened.refresh_from_db()
        assert reopened.is_erasure_stuck

        providers[1].failures = 1  # the decision outlives a failed attempt
        revoked = revoked_users.count(str(user.pk))
        assert _command("--redrive", str(reopened.pk), "--erase-active-user")[0] == 3
        assert revoked_users.count(str(user.pk)) == revoked + 1
        user.refresh_from_db()
        assert user.is_active is False
        assert _run_worker(reopened).status == DELETED

    @pytest.fixture
    def restored_in_grace(self, user, providers):
        closure = _due_closure(user)
        lifecycle.set_active(user.pk, True)
        return closure

    def test_restored_in_grace_it_is_not_erased(
        self, user, providers, restored_in_grace, gauges,
    ):
        closure = restored_in_grace
        STUCK.clear()
        for _ in range(3):
            process_expired_grace_periods()
        closure.refresh_from_db()
        assert (closure.status, closure.is_erasure_stuck) == (GRACE, True)
        assert closure.erasure_last_error == "UserActiveDuringErasure"
        assert [p["closure_id"] for p in STUCK] == [closure.pk]
        assert [p.anonymized for p in providers] == [0, 0]
        assert not ErasureRequest.objects.exists()
        assert gauges["gdpr_closure_erasures", ("stuck",)] == 1
        code, out = _command()
        assert code == 3
        assert "state=stuck" in out and "status=grace user=active" in out

        gdpr_orchestrator.cancel_closure(user.pk)
        closure.refresh_from_db()
        assert closure.status == AccountClosureRequest.STATUS_CANCELLED
        assert (closure.erasure_stuck_at, closure.erasure_last_error) == (None, "")
        assert _command()[0] == 0

    def test_restored_in_grace_only_the_flag_erases_it(
        self, user, providers, restored_in_grace,
    ):
        closure = restored_in_grace
        process_expired_grace_periods()
        with pytest.raises(CommandError, match="user_active"):
            _command("--redrive", str(closure.pk))
        # Being closed again does not take the decision either.
        lifecycle.set_active(user.pk, False)
        process_expired_grace_periods()
        with pytest.raises(CommandError, match="user_active"):
            _command("--redrive", str(closure.pk))
        closure.refresh_from_db()
        assert (closure.status, closure.is_erasure_stuck) == (GRACE, True)

        lifecycle.set_active(user.pk, True)
        assert _command("--redrive", str(closure.pk), "--erase-active-user")[0] == 0
        closure.refresh_from_db()
        assert closure.status == DELETED

    def test_a_direct_call_does_not_erase_it_either(self, user, providers, restored_in_grace):
        gdpr_orchestrator.execute_deletion(restored_in_grace)
        assert (restored_in_grace.status, restored_in_grace.is_erasure_stuck) == (GRACE, True)

    def test_restored_between_the_check_and_the_claim(
        self, user, providers, monkeypatch,
    ):
        closure = _due_closure(user)
        claim = gdpr_orchestrator._claim_closure

        def restored_first(row, registry):
            lifecycle.set_active(user.pk, True)
            return claim(row, registry)

        monkeypatch.setattr(gdpr_orchestrator, "_claim_closure", restored_first)
        process_expired_grace_periods()
        closure.refresh_from_db()
        assert closure.erasure_last_error == "UserActiveDuringErasure"
        assert [p.anonymized for p in providers] == [0, 0]

    def test_the_flag_alone_is_refused(self, db):
        with pytest.raises(CommandError, match="needs --redrive"):
            _command("--erase-active-user")

    def test_the_timeout_re_drive_leaves_it_alone(self, settings, user):
        settings.STAPEL_GDPR = gdpr_conf(DATA_OWNERS=["remote"], DATA_OWNERS_VERSION="act-1")
        closure = _run_worker(_due_closure(user))
        ErasurePart.objects.update(deadline=timezone.now() - timedelta(minutes=1))
        sweep_deletion_deadlines()
        type(user).objects.update(is_active=True)
        out = StringIO()
        call_command("gdpr_redrive_timeouts", stdout=out)
        assert "re-drove 0" in out.getvalue()
        assert _events(user, "gdpr.erasure.requested") == 1
        closure.refresh_from_db()
        assert closure.erasure_last_error == "UserActiveDuringErasure"

    def test_the_timeout_re_drive_respects_a_legal_hold(self, settings, user):
        settings.STAPEL_GDPR = gdpr_conf(DATA_OWNERS=["remote"], DATA_OWNERS_VERSION="act-2")
        closure = _run_worker(_due_closure(user))
        ErasurePart.objects.update(deadline=timezone.now() - timedelta(minutes=1))
        sweep_deletion_deadlines()
        LegalHold.objects.create(user_id=user.pk, reason="litigation")
        call_command("gdpr_redrive_timeouts", stdout=StringIO())
        assert _events(user, "gdpr.erasure.requested") == 1
        closure.refresh_from_db()
        assert not closure.is_erasure_stuck


@pytest.mark.django_db
class TestIssuerNotConfirmed:
    """stapel-gdpr runs in another project than the issuer."""

    def test_an_erasure_is_marked_and_does_not_read_as_complete(
        self, settings, user, providers, gauges,
    ):
        settings.JWT_CREATE_USERS_FROM_TOKEN = True
        providers[1].failures = 1
        closure = _run_worker(_due_closure(user))
        assert closure.issuer_unconfirmed is None
        assert "issuer not confirmed: 0" in _command()[1]

        code, out = _command("--redrive", str(closure.pk))
        assert (code, out) == (0, f"closure {closure.pk}: erased (issuer not confirmed)\n")
        closure.refresh_from_db()
        assert (closure.status, closure.issuer_unconfirmed) == (DELETED, True)
        assert closure.completeness_waived is False
        assert closure.erasure.outcome == ErasureRequest.OUTCOME_INCOMPLETE
        assert gauges["gdpr_account_closures_issuer_unconfirmed", ()] == 1
        assert _command() == (
            0, "reported erased, issuer not confirmed: 1\nstuck erasures: 0\n",
        )

    def test_a_confirmed_one_is_not(self, user, providers, gauges):
        closure = _run_worker(_due_closure(user))
        assert (closure.status, closure.issuer_unconfirmed) == (DELETED, False)
        assert closure.erasure.outcome == ErasureRequest.OUTCOME_COMPLETE
        assert gauges["gdpr_account_closures_issuer_unconfirmed", ()] == 0
        assert _command() == (0, "stuck erasures: 0\n")


@pytest.mark.django_db
class TestBatch:
    def _closures(self, n, status):
        from django.contrib.auth import get_user_model

        made = []
        for i in range(n):
            user = get_user_model().objects.create_user(
                username=f"b{i}", email=f"b{i}@example.com", password="x", is_active=False,
            )
            made.append(AccountClosureRequest.objects.create(
                user_id=user.pk, trigger="manual", status=status,
                grace_ends_at=timezone.now() - timedelta(days=n - i),
            ))
        return made

    def _statuses(self, rows):
        by_pk = dict(AccountClosureRequest.objects.values_list("pk", "status"))
        return [by_pk[row.pk] for row in rows]

    def test_a_backlog_is_taken_in_batches_oldest_first(self, settings, providers):
        settings.STAPEL_GDPR = {**settings.STAPEL_GDPR, "ERASURE_RETRY_BATCH": 2}
        rows = self._closures(5, DELETING)
        process_expired_grace_periods()
        assert self._statuses(rows) == [DELETED] * 2 + [DELETING] * 3
        process_expired_grace_periods()
        process_expired_grace_periods()
        assert self._statuses(rows) == [DELETED] * 5

    def test_failing_rows_do_not_starve_the_rest(self, settings, providers):
        settings.STAPEL_GDPR = {**settings.STAPEL_GDPR, "ERASURE_RETRY_BATCH": 1}
        rows = self._closures(2, DELETING)
        providers[1].failures = 1
        process_expired_grace_periods()
        process_expired_grace_periods()
        assert self._statuses(rows) == [DELETING, DELETED]

    @pytest.mark.parametrize("batch, status", [(0, DELETING), (1, GRACE)])
    def test_no_limit(self, settings, providers, batch, status):
        """Zero means none, and a grace period that just ended is not a retry."""
        settings.STAPEL_GDPR = {**settings.STAPEL_GDPR, "ERASURE_RETRY_BATCH": batch}
        rows = self._closures(3, status)
        process_expired_grace_periods()
        assert self._statuses(rows) == [DELETED] * 3


@pytest.mark.django_db
class TestErasedWithoutLocalOwner:
    def _check(self, databases=("default",)):
        return checks.check_erased_without_local_owner(databases=databases)

    def test_it_counts_accounts_erased_before_the_owner_appeared(
        self, settings, user, providers, django_assert_num_queries,
    ):
        assert _run_worker(_due_closure(user)).status == DELETED
        assert self._check() == []

        settings.STAPEL_GDPR = gdpr_conf(DATA_OWNERS=["steady"], DATA_OWNERS_VERSION="a")
        ErasurePart.objects.filter(owner="steady").delete()
        with django_assert_num_queries(1):
            (finding,) = self._check()
        assert finding.id == "gdpr.W018"
        assert "steady: 1" in finding.msg
        assert str(user.pk) not in finding.msg

    def test_an_owner_without_a_provider_is_not_counted(self, settings, user, providers):
        _run_worker(_due_closure(user))
        settings.STAPEL_GDPR = gdpr_conf(
            DATA_OWNERS=["steady", "flaky", {"name": "absent", "kind": "local"}],
        )
        assert self._check() == []

    def test_no_database_access_unless_asked_for(self, providers, django_assert_num_queries):
        with django_assert_num_queries(0):
            assert self._check(databases=None) == []
