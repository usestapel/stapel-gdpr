"""When an account may be erased without its own closure, and what proves it.

The user row is read in every case here, never the state alone.
"""
import uuid
from datetime import timedelta
from unittest import mock

import pytest
from django.contrib.auth import get_user_model
from django.core.management.base import CommandError
from django.utils import timezone

from stapel_core.comm import FunctionCallError, call, emit
from stapel_core.gdpr.identity import IDENTITY_FIELDS

from stapel_gdpr import client, lifecycle
from stapel_gdpr.models import (
    AccountClosureRequest,
    ErasurePart,
    ErasureRequest,
    LegalHold,
    ReRegistrationHash,
)
from stapel_gdpr.orchestrator import gdpr_orchestrator
from stapel_gdpr.reregistration import store_hashes
from stapel_gdpr.tasks import process_expired_grace_periods, sweep_deletion_deadlines
from tests.test_account_identity_erasure import (  # noqa: F401 - fixtures and helpers
    ANSWERING,
    COMPLETE,
    DELETED,
    _audit,
    _falsely_deleted,
    _is_on_file,
    _post,
    _reports,
    _requeue,
    _restore,
    _row,
    _wiring,
    person,
    request_erasure,
)

pytestmark = pytest.mark.django_db
INCOMPLETE = ErasureRequest.OUTCOME_INCOMPLETE


def _set(person, **fields):  # noqa: F811
    get_user_model().objects.filter(pk=person.pk).update(**fields)


def _close(person):  # noqa: F811
    gdpr_orchestrator.execute_deletion(gdpr_orchestrator.initiate_closure(person.pk))


def _worker():
    AccountClosureRequest.objects.update(erasure_next_attempt_at=timezone.now())
    process_expired_grace_periods()


# Strategies a host can configure -------------------------------------------


def same_every_time(user):
    user.username = f"gone-{user.pk.hex[:12]}"
    user.email = f"gone-{user.pk.hex[:12]}@example.org"
    user.phone = None
    user.is_active = False
    user.save()


def leaves_the_username(user):
    user.email = user.phone = None
    user.is_active = False
    user.save()


def changes_the_case(user):
    user.email = user.email.upper()
    user.username, user.phone = f"gone-{user.pk.hex[:12]}", None
    user.save()


def moves_the_email(user):
    user.username, user.email, user.phone = user.email, None, None
    user.save()


def forgets_the_phone(user):
    user.username, user.email = f"gone-{user.pk.hex[:12]}", None
    user.save()  # stapel-core rewrites the number as E.164


def moves_the_phone(user):
    user.username, user.email, user.phone = user.phone.lstrip("+"), None, None
    user.save()


def tidies_the_email(user):
    user.username, user.phone = f"gone-{user.pk.hex[:12]}", None
    user.email = user.email.strip().lower()
    user.save()


def one_address_for_all(user):
    user.username, user.phone = f"gone-{user.pk.hex[:12]}", None
    user.email = "erased@example.org"
    user.save()


def _use(settings, strategy):
    settings.STAPEL_GDPR = {
        **settings.STAPEL_GDPR, "PRIMARY_IDENTITY_ERASURE": f"{__name__}.{strategy.__name__}",
    }


# ---------------------------------------------------------------------------
# The row is measured whatever erased it
# ---------------------------------------------------------------------------


class TestMeasuredUnderEveryStrategy:
    @pytest.fixture(params=["anonymize", "delete", "host"])
    def strategy(self, request, settings):
        if request.param == "host":
            _use(settings, same_every_time)
        else:
            settings.STAPEL_GDPR = {
                **settings.STAPEL_GDPR, "PRIMARY_IDENTITY_ERASURE": request.param,
            }
        return request.param

    def _row_back(self, person, **over):  # noqa: F811
        if get_user_model().objects.filter(pk=person.pk).exists():
            _restore(person)
        else:
            person.save(force_insert=True)
        if over:
            _set(person, **over)

    @pytest.mark.parametrize("contacts", [True, False], ids=["contacts", "username-only"])
    @pytest.mark.parametrize("active", [True, False], ids=["active", "inactive"])
    def test_a_row_restored_before_the_last_receipt(self, person, strategy, contacts, active):  # noqa: F811
        if not contacts:
            _set(person, email=None, phone=None)
            person.refresh_from_db()
        ANSWERING.discard("billing")
        request_erasure("account", str(person.pk))
        (report,) = _reports(person)
        assert report.closure.identity_erased_at and report.outcome == "pending"

        self._row_back(person, is_active=active)
        gdpr_orchestrator.mark_section_erased(report.correlation_id, "billing")
        report.refresh_from_db()
        if active:
            assert report.state == ErasureRequest.STATE_ERASING
            assert report.outcome == INCOMPLETE
            assert "username" in report.identity_problem
            for value in (person.username, person.email, person.phone):
                assert not value or value not in report.identity_problem
            _worker()
            assert AccountClosureRequest.objects.get().is_erasure_stuck
            gdpr_orchestrator.redrive_closure(report.closure_id, erase_active_user=True)
            report = ErasureRequest.objects.get(pk=report.pk)
        assert (report.state, report.outcome) == (DELETED, COMPLETE)
        assert lifecycle.unerased_fields(person.pk) == []

    def test_an_older_address_is_an_identity_too(self, person, strategy):  # noqa: F811
        """A backup can hold an e-mail the account no longer had when it was closed."""
        request_erasure("account", str(person.pk))
        self._row_back(person, email="earlier@example.com", is_active=False)
        assert "email" in lifecycle.identity_left(_row(person))
        assert _audit()[0] == 3


class TestHostStrategies:
    @pytest.mark.parametrize("strategy, field", [
        (leaves_the_username, "username"), (changes_the_case, "email"),
        (moves_the_email, "username"),
    ])
    def test_a_value_it_leaves_is_named_and_never_complete(
        self, settings, person, strategy, field,  # noqa: F811
    ):
        _use(settings, strategy)
        request_erasure("account", str(person.pk))
        _worker()
        (report,) = _reports(person)
        assert (report.state, report.outcome) == (ErasureRequest.STATE_ERASING, INCOMPLETE)
        assert "username" in report.identity_problem
        assert _is_on_file(person)  # rolled back, so it can be tried again
        assert report.closure.erasure_last_error.startswith("primary_identity:")

    @pytest.mark.parametrize("stored", [
        "+12025550147", "+1 202-555-0147", "+1 (202) 555-0147", "+44 (0)2079460018",
    ])
    @pytest.mark.parametrize("strategy, field", [
        (forgets_the_phone, "phone"), (moves_the_phone, "username"),
    ])
    def test_a_phone_in_another_format_is_the_same_phone(
        self, settings, person, stored, strategy, field,  # noqa: F811
    ):
        _use(settings, strategy)
        _set(person, phone=stored)  # an import, or a row older than the format
        request_erasure("account", str(person.pk))
        (report,) = _reports(person)
        assert (report.state, report.outcome) == (ErasureRequest.STATE_ERASING, INCOMPLETE)
        assert _row(person).phone == stored
        with pytest.raises(RuntimeError, match=f"still carries {field}"):
            lifecycle.erase_identity(person.pk)

    def test_an_email_in_another_spelling_is_the_same_email(self, settings, person):  # noqa: F811
        _use(settings, tidies_the_email)
        _set(person, email=" Jane.Doe@Example.COM ")
        request_erasure("account", str(person.pk))
        (report,) = _reports(person)
        assert (report.state, report.outcome) == (ErasureRequest.STATE_ERASING, INCOMPLETE)
        with pytest.raises(RuntimeError, match="still carries email"):
            lifecycle.erase_identity(person.pk)

    def test_the_status_says_why(self, settings, person, authed_client, user):  # noqa: F811
        _use(settings, leaves_the_username)
        result = request_erasure("account", str(person.pk), requested_by=str(user.pk))
        body = authed_client.get(f"/gdpr/api/v1/erasures/{result['request_id']}").json()
        assert body["outcome"] == "incomplete"
        assert body["identity_problem"].startswith("user row: ")

    def test_what_it_left_is_recorded_without_a_value(self, settings, person):  # noqa: F811
        _use(settings, same_every_time)
        request_erasure("account", str(person.pk))
        recorded = AccountClosureRequest.objects.get().identity_placeholder
        assert set(recorded) == {"username", "email"}
        assert _row(person).username not in str(recorded)
        assert lifecycle.identity_left(_row(person)) == []
        _set(person, username=person.username)
        assert lifecycle.identity_left(_row(person)) == ["username"]

    def test_one_field_written_back_is_erased_again(self, settings, person):  # noqa: F811
        _use(settings, same_every_time)
        ANSWERING.discard("billing")
        request_erasure("account", str(person.pk))
        _set(person, phone=person.phone)
        (report,) = _reports(person)
        gdpr_orchestrator.mark_section_erased(report.correlation_id, "billing")
        report.refresh_from_db()
        assert report.state == DELETED and _row(person).phone is None

    @pytest.mark.parametrize("contacts", [True, False], ids=["contacts", "username-only"])
    def test_one_erased_before_that_was_recorded(self, settings, person, contacts):  # noqa: F811
        _use(settings, same_every_time)
        if not contacts:
            _set(person, email=None, phone=None)
        request_erasure("account", str(person.pk))
        AccountClosureRequest.objects.update(identity_placeholder=None)
        code, out, _ = _audit()
        assert code == 0 and "cannot be judged: 1" in out
        with pytest.raises(CommandError, match="1 cannot be judged"):
            _requeue(dry_run=True)

        request_erasure("account", str(person.pk))
        report = _reports(person)[-1]
        assert (report.state, report.outcome) == (DELETED, COMPLETE)
        assert AccountClosureRequest.objects.filter(identity_placeholder__isnull=False).count() == 1
        code, out, _ = _audit()
        assert code == 0 and "cannot be judged" not in out

    def _closed_by_0_10_1(self, account):
        """The rows that 0.10.1 with stapel-auth leaves, built here directly.

        No record of the placeholder, and a hash of it: stapel-auth's owner reads
        the row once more on ``user.deleted``.
        """
        _close(account)
        AccountClosureRequest.objects.filter(user_id=account.pk).update(identity_placeholder=None)
        store_hashes(account.pk, email=_row(account).email, phone=_row(account).phone)

    @pytest.mark.parametrize("strategy", [same_every_time, one_address_for_all])
    def test_a_remembered_placeholder_is_no_person(self, settings, person, user, strategy):  # noqa: F811
        _use(settings, strategy)
        self._closed_by_0_10_1(user)
        self._closed_by_0_10_1(person)
        hashes = ReRegistrationHash.objects.filter(hash_type="email").count()
        assert hashes == (4 if strategy is same_every_time else 3)
        code, out, _ = _audit()
        assert code == 0 and "cannot be judged: 2" in out

        request_erasure("account", str(person.pk))
        report = _reports(person)[-1]
        assert (report.state, report.outcome) == (DELETED, COMPLETE)
        assert report.closure.erasure_last_error == ""
        code, out, _ = _audit()
        assert code == 0 and "cannot be judged: 1" in out

    def test_a_remembered_address_still_is_one(self, settings, person):  # noqa: F811
        _use(settings, same_every_time)
        self._closed_by_0_10_1(person)
        _restore(person)
        _set(person, is_active=False)
        assert lifecycle.identity_left(_row(person)) == ["email", "phone", "username"]
        assert _audit()[0] == 3

    def test_an_address_of_a_later_closure_is_one(self, settings, person):  # noqa: F811
        """Restored, changed and closed again: remembered after the first erasure."""
        _use(settings, same_every_time)
        self._closed_by_0_10_1(person)
        _restore(person)
        _set(person, email="second@example.com")
        self._closed_by_0_10_1(person)
        assert lifecycle.identity_left(_row(person)) == []
        _set(person, email="second@example.com")
        assert "email" in lifecycle.identity_left(_row(person))

    def test_without_the_time_of_the_erasure_it_is_listed(self, settings, person):  # noqa: F811
        _use(settings, same_every_time)
        self._closed_by_0_10_1(person)
        AccountClosureRequest.objects.update(identity_erased_at=None)
        assert lifecycle.identity_left(_row(person)) == ["email", "username"]
        assert _audit()[0] == 3

    def test_the_strategy_sees_the_values_it_has_to_erase(self, settings, person):  # noqa: F811
        """Also those of an account with nothing but a user name."""
        _set(person, email=None, phone=None)
        _use(settings, same_every_time)
        seen, erase = [], same_every_time
        with mock.patch(
            f"{__name__}.same_every_time",
            lambda user: (seen.append(user.username), erase(user)),
        ):
            request_erasure("account", str(person.pk))
        assert seen == [person.username]

    def test_one_in_flight_during_the_upgrade(self, settings, person):  # noqa: F811
        _use(settings, same_every_time)
        ANSWERING.discard("billing")
        request_erasure("account", str(person.pk))
        AccountClosureRequest.objects.update(identity_placeholder=None)
        (report,) = _reports(person)
        gdpr_orchestrator.mark_section_erased(report.correlation_id, "billing")
        report.refresh_from_db()
        assert (report.state, report.outcome) == (DELETED, COMPLETE)
        assert AccountClosureRequest.objects.get().identity_placeholder


# ---------------------------------------------------------------------------
# After a restore: the exit code is measured on the rows
# ---------------------------------------------------------------------------


class TestRestoreExitCode:
    def test_processing_off_fails_every_run_until_it_is_erased(self, settings, person):  # noqa: F811
        _close(person)
        _restore(person)
        wiring = settings.STAPEL_GDPR
        settings.STAPEL_GDPR = {**wiring, "ACCOUNT_CLOSURE_PROCESSING_ENABLED": False}
        for _ in range(3):
            with pytest.raises(CommandError, match="1 account") as stop:
                _requeue()
            assert stop.value.returncode == 1 and _is_on_file(person)
        assert AccountClosureRequest.objects.count() == 2
        settings.STAPEL_GDPR = wiring
        _worker()
        _requeue()
        assert not _is_on_file(person)

    def test_a_failing_owner_fails_every_run(self, person):  # noqa: F811
        _close(person)
        _restore(person)
        with mock.patch.object(lifecycle, "erase_identity", side_effect=RuntimeError):
            for _ in range(2):
                with pytest.raises(CommandError, match="1 account"):
                    _requeue()

    @pytest.mark.parametrize("answers", [True, False], ids=["answered", "silent"])
    def test_a_run_before_the_user_table_is_back(self, person, answers):  # noqa: F811
        _close(person)
        if not answers:
            ANSWERING.clear()
        _requeue()
        _restore(person)
        assert _row(person).is_active
        with pytest.raises(CommandError, match="active") as stop:
            _requeue(yes=False)
        assert stop.value.returncode == 2 and _is_on_file(person)
        _requeue()
        assert not _is_on_file(person)

    def test_a_dry_run_measures_too(self, person):  # noqa: F811
        _close(person)
        _restore(person)
        with pytest.raises(CommandError, match="1 account"):
            _requeue(dry_run=True, yes=False)
        assert len(_reports(person)) == 1 and _row(person).is_active

    def test_its_own_records_are_lost(self, person):  # noqa: F811
        _close(person)
        ErasureRequest.objects.all().delete()
        AccountClosureRequest.objects.all().delete()
        _restore(person)
        for _ in range(2):
            with pytest.raises(CommandError, match="records are lost") as stop:
                _requeue()
            assert stop.value.returncode == 2
        assert "re-queued 0" in _requeue(confirm_no_later_erasures=True)
        assert "no account erasure is on record" in _audit()[1]

    def test_a_record_from_before_the_backup_is_no_evidence(self, person):  # noqa: F811
        """Nor is what an earlier run of this command opened."""
        _close(person)
        now = timezone.now()
        ErasureRequest.objects.update(completed_at=now - timedelta(hours=2))
        with pytest.raises(CommandError, match="records are lost"):
            _requeue()
        assert len(_reports(person)) == 1  # nothing written
        _requeue(confirm_no_later_erasures=True)
        assert len(_reports(person)) == 2
        with pytest.raises(CommandError, match="records are lost"):
            _requeue()

    def test_active_accounts_are_shown_before_anything_is_written(self, person):  # noqa: F811
        _close(person)
        _restore(person)
        seen = timezone.now() - timedelta(days=3)
        _set(person, last_login=seen)
        with mock.patch("django.core.management.base.OutputWrapper.write") as write, \
                pytest.raises(CommandError) as stop:
            _requeue(yes=False)
        printed = " ".join(str(c.args[0]) for c in write.call_args_list)
        assert f"account={person.pk} active=yes last_login={seen.isoformat()}" in printed
        assert "on file to close: 1, active: 1" in printed
        assert stop.value.returncode == 2
        assert len(_reports(person)) == 1 and _row(person).is_active

    def test_an_inactive_one_needs_no_flag(self, person):  # noqa: F811
        _close(person)
        _restore(person)
        _set(person, is_active=False)
        _requeue(yes=False)
        assert not _is_on_file(person)


# ---------------------------------------------------------------------------
# An active account is closed only when the caller says so
# ---------------------------------------------------------------------------


def _service(person, **flag):  # noqa: F811
    gdpr_orchestrator.request_erasure("account", str(person.pk), **flag)


def _client(person, **flag):  # noqa: F811
    client.request_erasure("account", str(person.pk), **flag)


def _function(person, **flag):  # noqa: F811
    call("gdpr.erasure.request", {
        "subject_type": "account", "subject_key": str(person.pk), **flag,
    })


def _action(person, **flag):  # noqa: F811
    emit("gdpr.erasure.open", {
        "subject_type": "account", "subject_key": str(person.pk), **flag,
    })


def _redrive(person, **flag):  # noqa: F811
    source = _falsely_deleted(person)
    gdpr_orchestrator.request_erasure(
        "account", str(person.pk), origin="admin", source_request=source, **flag,
    )


WAYS = [_service, _client, _function, _action, _redrive]


class TestActiveAccounts:
    @pytest.mark.parametrize("way", WAYS)
    @pytest.mark.parametrize("active", [True, False], ids=["active", "inactive"])
    @pytest.mark.parametrize("flag", [{}, {"close_active_account": True}], ids=["plain", "flag"])
    def test_the_matrix(self, person, way, active, flag):  # noqa: F811
        _set(person, is_active=active)
        refused = None
        try:
            way(person, **flag)
        except (ValueError, FunctionCallError) as exc:
            refused = str(exc)
        if active and not flag:
            assert way is _action or "account_active" in refused
            assert _is_on_file(person) and _row(person).is_active
            assert not AccountClosureRequest.objects.exists()
            assert len(_reports(person)) == (way is _redrive)
        else:
            assert refused is None and not _is_on_file(person)
            assert _reports(person)[-1].outcome == COMPLETE

    def test_anything_but_true_is_not_consent(self, person):  # noqa: F811
        from stapel_gdpr.functions import open_from_payload

        with pytest.raises(ValueError, match="account_active"):
            open_from_payload({
                "subject_type": "account", "subject_key": str(person.pk),
                "close_active_account": "false",
            })

    def test_the_key_is_sent_only_when_needed(self, person):  # noqa: F811
        with mock.patch.object(client, "_remote", return_value=True), \
                mock.patch("stapel_core.comm.call") as sent:
            client.request_erasure("account", "x")
            client.request_erasure("account", "x", close_active_account=True)
        plain, consent = (c.args[1] for c in sent.call_args_list)
        assert "close_active_account" not in plain
        assert consent["close_active_account"] is True

    @pytest.mark.parametrize("error, status, key", [
        ("account_active", 400, "error.400.gdpr.unknown_subject_type"),
        ("closure_already_pending", 409, "error.409.gdpr.closure_already_pending"),
    ])
    def test_the_endpoint_when_the_row_changes_under_it(self, person, error, status, key):  # noqa: F811
        with mock.patch.object(gdpr_orchestrator, "request_erasure", side_effect=ValueError(error)), \
                mock.patch("stapel_gdpr.views.is_user_on_file", return_value=False):
            response = _post(person)
        assert response.status_code == status
        assert response.json()["localizable_error"] == key

    def test_the_mirror_audit_shows_who_is_active(self, settings, person):  # noqa: F811
        from io import StringIO

        from django.core.management import call_command

        settings.STAPEL_GDPR = {**settings.STAPEL_GDPR, "IDENTITY_MIRRORS": ["chat"]}
        _falsely_deleted(person)
        out = StringIO()
        with pytest.raises(SystemExit):
            call_command("gdpr_audit_mirror_receipts", stdout=out)
        assert "active=yes last_login=- missing=chat" in out.getvalue()


# ---------------------------------------------------------------------------
# A guest is not closed
# ---------------------------------------------------------------------------


class TestGuests:
    @pytest.mark.parametrize("way", WAYS)
    def test_the_owners_are_asked_and_the_session_stays(self, guest, guest_client, way):
        way(guest)
        report = _reports(guest)[-1]
        assert (report.state, report.outcome, report.closure) == (DELETED, COMPLETE, None)
        assert _row(guest).is_active and _row(guest).username == guest.username
        ErasureRequest.objects.filter(pk=report.pk).update(requested_by=guest.pk)
        assert guest_client.get(f"/gdpr/api/v1/erasures/{report.pk}").status_code == 200
        assert _audit()[0] == 0

    def test_the_endpoint_accepts_one(self, guest):
        assert _post(guest).status_code == 202

    @pytest.mark.parametrize("fields", [
        {"email": "guest@example.com"}, {"phone": "+15550001122"}, {"username": "anon_jane"},
    ], ids=["email", "phone", "chosen-name"])
    def test_one_that_names_a_person_is_an_account(self, guest, fields):
        _set(guest, **fields)
        with pytest.raises(ValueError, match="account_active"):
            gdpr_orchestrator.request_erasure("account", str(guest.pk))
        request_erasure("account", str(guest.pk))
        assert _reports(guest)[0].closure.status == AccountClosureRequest.STATUS_DELETED
        assert lifecycle.unerased_fields(guest.pk) == []

    @pytest.mark.parametrize("field", [f for f in IDENTITY_FIELDS if f != "username"])
    def test_any_identity_field_makes_it_an_account(self, guest, field):
        _set(guest, **{field: {
            "email": "guest@example.com", "avatar": "https://example.com/a.png",
            "last_login_ip": "192.0.2.1",
        }.get(field, "Jane")})
        assert _post(guest).status_code == 400
        with pytest.raises(ValueError, match="account_active"):
            gdpr_orchestrator.request_erasure("account", str(guest.pk))
        assert _row(guest).is_active and not _reports(guest)

        request_erasure("account", str(guest.pk))
        (report,) = _reports(guest)
        assert (report.state, report.outcome) == (DELETED, COMPLETE)
        assert report.closure.status == AccountClosureRequest.STATUS_DELETED
        assert not _row(guest).is_active
        assert field == "email" or not getattr(_row(guest), field)

    def test_a_registered_account_with_such_a_name_is_no_guest(self, person):  # noqa: F811
        _set(person, username="anon_0123abcd", email=None, phone=None)
        assert lifecycle.identity_left(_row(person)) == ["username"]

    def test_a_guest_can_still_close_and_cancel(self, guest):
        gdpr_orchestrator.initiate_closure(guest.pk)
        gdpr_orchestrator.cancel_closure(guest.pk)
        assert _row(guest).is_active
        _close(guest)
        assert _row(guest).username.startswith("deleted-")


# ---------------------------------------------------------------------------
# One closure per account, and none reopens an erased one
# ---------------------------------------------------------------------------


class TestErasedAccounts:
    def test_a_closure_does_not_start_on_an_erased_account(self, person):  # noqa: F811
        request_erasure("account", str(person.pk))
        with pytest.raises(ValueError, match="closure_already_pending"):
            gdpr_orchestrator.initiate_closure(person.pk)
        assert AccountClosureRequest.objects.count() == 1

    @pytest.mark.parametrize("strategy", ["anonymize", "delete", f"{__name__}.same_every_time"])
    def test_cancelling_does_not_reactivate_an_erased_row(self, settings, person, strategy):  # noqa: F811
        """An earlier release could leave a second closure in grace."""
        settings.STAPEL_GDPR = {**settings.STAPEL_GDPR, "PRIMARY_IDENTITY_ERASURE": strategy}
        request_erasure("account", str(person.pk))
        AccountClosureRequest.objects.create(
            user_id=person.pk, trigger="manual", grace_ends_at=timezone.now() + timedelta(days=30),
        )
        with pytest.raises(ValueError, match="no_active_closure"):
            gdpr_orchestrator.cancel_closure(person.pk)
        assert not lifecycle.is_user_active(person.pk)

    def test_a_restored_account_can_be_closed_again(self, person):  # noqa: F811
        _close(person)
        _restore(person)
        gdpr_orchestrator.initiate_closure(person.pk)
        gdpr_orchestrator.cancel_closure(person.pk)
        assert _row(person).is_active


def test_a_held_guest_is_refused_like_any_account(guest):
    LegalHold.objects.create(user_id=guest.pk, reason="case")
    with pytest.raises(ValueError, match="legal_hold"):
        gdpr_orchestrator.request_erasure("account", str(guest.pk))


def test_a_silent_owner_does_not_hide_the_row(person):  # noqa: F811
    """Timed out, restored and active: the reason names both."""
    ANSWERING.discard("billing")
    request_erasure("account", str(person.pk))
    _restore(person)
    ErasurePart.objects.filter(state="pending").update(deadline=timezone.now() - timedelta(minutes=1))
    sweep_deletion_deadlines()
    (report,) = _reports(person)
    assert report.outcome == INCOMPLETE and report.unanswered_owners == ["billing"]
    assert report.identity_problem == "user row: email, phone, username not erased"


def test_no_plain_identifier_is_kept(person):  # noqa: F811
    request_erasure("account", str(person.pk))
    kept = str(list(AccountClosureRequest.objects.values())) + str(
        list(ReRegistrationHash.objects.values()))
    for value in (person.email, person.phone, person.username):
        assert value not in kept
    assert uuid.UUID(str(person.pk))
