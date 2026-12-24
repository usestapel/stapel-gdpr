"""An account erasure is not complete while its user row still names a person.

The identity on the user row was erased by an account closure only. Every other
way to erase an ``account`` left e-mail, phone and username in place and
reported ``deleted``. These tests hold all of them to one invariant, read from
the row: no report says deleted or complete while the row has an identity.
"""
import functools
import json
import uuid
from datetime import timedelta
from io import StringIO

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from stapel_core.comm import FunctionCallError, emit, subscribe_action
from stapel_core.gdpr import GDPRProvider, gdpr_registry

from stapel_gdpr import client, lifecycle
from stapel_gdpr.models import (
    AccountClosureRequest,
    ErasurePart,
    ErasureRequest,
    LegalHold,
    ReRegistrationHash,
)
from stapel_gdpr.orchestrator import gdpr_orchestrator
from stapel_gdpr.tasks import process_expired_grace_periods, sweep_deletion_deadlines
from tests.support import gdpr_conf, revoked_users

#: The accounts here are active, and these tests are not about that.
request_erasure = functools.partial(client.request_erasure, close_active_account=True)

DELETED = ErasureRequest.STATE_DELETED
COMPLETE = ErasureRequest.OUTCOME_COMPLETE

#: Owners that answer, and the topics this module has seen.
ANSWERING: set[str] = set()
SEEN: list[tuple[str, dict]] = []


def _owner_side(event):
    SEEN.append(("gdpr.erasure.requested", dict(event.payload)))
    for owner in sorted(ANSWERING):
        emit("gdpr.section.erased", {
            "owner": owner, "correlation_id": event.payload["correlation_id"],
        })


subscribe_action("gdpr.erasure.requested", _owner_side)
for _topic in ("user.deleted", "user.sessions_revoked", "user.deletion_initiated"):
    subscribe_action(_topic, lambda event, topic=_topic: SEEN.append((topic, dict(event.payload))))


@pytest.fixture(autouse=True)
def _wiring(settings):
    settings.STAPEL_GDPR = gdpr_conf(
        DATA_OWNERS={"recordings": ["account", "recording"], "billing": ["account"]},
        DATA_OWNERS_VERSION="identity-1",
    )
    ANSWERING.clear()
    ANSWERING.update({"recordings", "billing"})
    SEEN.clear()
    revoked_users.clear()
    yield
    ANSWERING.clear()
    SEEN.clear()


@pytest.fixture
def person(db):
    return get_user_model().objects.create_user(
        username=f"person-{uuid.uuid4().hex[:8]}",
        email=f"{uuid.uuid4().hex[:8]}@example.com",
        phone=f"+1555{uuid.uuid4().int % 10**7:07d}",
    )


def _row(person):
    return get_user_model().objects.get(pk=person.pk)


def _is_on_file(person) -> bool:
    row = _row(person)
    return bool(
        row.email == person.email or row.phone == person.phone or row.username == person.username
    )


def _reports(person):
    return list(ErasureRequest.objects.filter(subject_key=str(person.pk)).order_by("pk"))


def _assert_honest(person):
    """THE invariant, over every report of this account."""
    if _is_on_file(person):
        for report in _reports(person):
            assert report.state != DELETED, report
            assert report.outcome != COMPLETE, report


def _falsely_deleted(person, **fields):
    """What releases up to 0.10.1 left behind: a complete report and an intact row."""
    report = ErasureRequest.objects.create(
        subject_type="account", subject_key=str(person.pk), state=DELETED,
        completed_at=timezone.now(), correlation_id=str(uuid.uuid4()), **fields,
    )
    for owner in ("recordings", "billing"):
        report.parts.create(owner=owner, state=ErasurePart.STATE_DONE, receipt_at=timezone.now())
    return report


def _restore(person):
    """Put the user row of the backup back, as a database restore does."""
    fields = {
        f.attname: getattr(person, f.attname)
        for f in person._meta.concrete_fields if not f.primary_key
    }
    get_user_model().objects.filter(pk=person.pk).update(**fields)


def _requeue(**options):
    out, err = StringIO(), StringIO()
    options = {
        "restored_from": (timezone.now() - timedelta(hours=1)).isoformat(), "yes": True, **options,
    }
    call_command("gdpr_requeue_after_restore", stdout=out, stderr=err, **options)
    return out.getvalue() + err.getvalue()


def _staff_client():
    from rest_framework.test import APIClient

    client = APIClient()
    client.force_authenticate(user=get_user_model().objects.create_user(
        username=f"staff-{uuid.uuid4().hex[:8]}", email=f"{uuid.uuid4().hex[:8]}@example.com",
        is_staff=True,
    ))
    return client


def _post(person):
    return _staff_client().post(
        "/gdpr/api/v1/erasures", {"subject_type": "account", "subject_key": str(person.pk)}, format="json",
    )


# ---------------------------------------------------------------------------
# The three reproductions
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestReproductions:
    def test_the_endpoint(self, person):
        assert _post(person).status_code in (202, 400)
        _assert_honest(person)

    def test_a_call_from_host_code(self, person):
        request_erasure("account", str(person.pk))
        _assert_honest(person)

    def test_the_requeue_after_a_restore(self, person):
        closure = gdpr_orchestrator.initiate_closure(person.pk)
        gdpr_orchestrator.execute_deletion(closure)
        assert _reports(person)[0].state == DELETED and not _is_on_file(person)
        _restore(person)
        assert _is_on_file(person)
        _requeue()
        clone = ErasureRequest.objects.get(origin=ErasureRequest.ORIGIN_RESTORE_REQUEUE)
        assert not (clone.state == DELETED and _is_on_file(person))


# ---------------------------------------------------------------------------
# Every way to erase an account, one invariant
# ---------------------------------------------------------------------------


def _by_endpoint(person):
    _post(person)


def _by_client(person):
    request_erasure("account", str(person.pk))


def _by_action(person):
    emit("gdpr.erasure.open", {
        "subject_type": "account", "subject_key": str(person.pk), "close_active_account": True,
    })


def _by_function(person):
    from stapel_core.comm import call

    call("gdpr.erasure.request", {
        "subject_type": "account", "subject_key": str(person.pk), "origin": "dsar",
        "close_active_account": True,
    })


def _by_redrive(person):
    """The documented call for an erasure an audit listed."""
    source = _reports(person)[-1]
    gdpr_orchestrator.request_erasure(
        source.subject_type, source.subject_key, workspace_id=source.workspace_id,
        requested_by=source.requested_by, origin="admin", source_request=source,
        close_active_account=True,
    )


def _by_requeue(person):
    try:
        _requeue()
    except CommandError:
        pass


ERASES = [_by_client, _by_action, _by_function, _by_redrive, _by_requeue]
EVERY = [*ERASES, _by_endpoint]


def _start(person, way):
    """Run one way; the two that need an earlier report start from a false one."""
    if way in (_by_redrive, _by_requeue):
        _falsely_deleted(person)
    ErasureRequest.objects.filter(state=DELETED).update(note="history")
    try:
        way(person)
    except (ValueError, FunctionCallError):
        pass  # refused; the caller of a Function gets it wrapped
    return [r for r in _reports(person) if r.note != "history"]


def _sweeps():
    ErasurePart.objects.filter(state=ErasurePart.STATE_PENDING).update(
        deadline=timezone.now() - timedelta(minutes=1),
    )
    sweep_deletion_deadlines()
    AccountClosureRequest.objects.update(erasure_next_attempt_at=timezone.now())
    process_expired_grace_periods()
    sweep_deletion_deadlines()


def _honest(person, reports):
    for report in reports:
        report.refresh_from_db()
        if _is_on_file(person):
            assert report.state != DELETED and report.outcome != COMPLETE


@pytest.mark.django_db
class TestInvariant:
    @pytest.mark.parametrize("way", EVERY)
    @pytest.mark.parametrize("answering", [
        {"recordings", "billing"}, {"recordings"}, set(),
    ], ids=["all", "one", "none"])
    @pytest.mark.parametrize("held", [False, True], ids=["free", "held"])
    @pytest.mark.parametrize("switch", [True, False], ids=["on", "off"])
    @pytest.mark.parametrize("waiver", [False, True], ids=["strict", "waived"])
    def test_no_report_outruns_the_row(
        self, settings, person, way, answering, held, switch, waiver,
    ):
        settings.STAPEL_GDPR = {
            **settings.STAPEL_GDPR, "ACCOUNT_CLOSURE_PROCESSING_ENABLED": switch,
            "ALLOW_ERASURE_WITHOUT_RECEIPTS": waiver,
        }
        ANSWERING.clear()
        ANSWERING.update(answering)
        if held:
            LegalHold.objects.create(user_id=person.pk, reason="case")
        reports = _start(person, way)
        _honest(person, reports)
        _sweeps()
        _honest(person, reports)
        if held or not switch or way is _by_endpoint:
            assert _is_on_file(person)
        for report in reports:
            if answering != {"recordings", "billing"} and not waiver:
                assert report.state != DELETED

    @pytest.mark.parametrize("way", ERASES)
    def test_it_ends_with_the_identity_erased(self, person, way):
        (report,) = _start(person, way)
        assert not _is_on_file(person)
        assert (report.state, report.outcome) == (DELETED, COMPLETE)
        assert report.closure.status == AccountClosureRequest.STATUS_DELETED
        assert not _row(person).is_active

    @pytest.mark.parametrize("way", ERASES)
    def test_a_silent_owner_is_a_timeout(self, person, way):
        ANSWERING.discard("billing")
        (report,) = _start(person, way)
        assert report.state == ErasureRequest.STATE_ERASING
        ErasurePart.objects.filter(state=ErasurePart.STATE_PENDING).update(
            deadline=timezone.now() - timedelta(minutes=1),
        )
        sweep_deletion_deadlines()
        report.refresh_from_db()
        assert report.state == ErasureRequest.STATE_TIMEOUT
        assert report.outcome == ErasureRequest.OUTCOME_INCOMPLETE

    @pytest.mark.parametrize("way", ERASES)
    def test_an_undeclared_mirror_still_holds_it(self, settings, person, way):
        settings.STAPEL_GDPR = {**settings.STAPEL_GDPR, "IDENTITY_MIRRORS": ["chat"]}
        (report,) = _start(person, way)
        assert not _is_on_file(person)
        assert report.state == ErasureRequest.STATE_ERASING
        assert report.mirror_problems

    @pytest.mark.parametrize("way", [_by_client, _by_redrive, _by_requeue, _by_endpoint])
    def test_an_erased_account_is_asked_for_again_without_a_closure(self, person, way):
        gdpr_orchestrator.execute_deletion(gdpr_orchestrator.initiate_closure(person.pk))
        before = _row(person).username
        SEEN.clear()
        way(person)
        report = _reports(person)[-1]
        assert len(_reports(person)) == 2
        assert (report.state, report.outcome, report.closure) == (DELETED, COMPLETE, None)
        assert [topic for topic, _ in SEEN] == ["gdpr.erasure.requested"]
        assert _row(person).username == before  # no second tombstone


# ---------------------------------------------------------------------------
# It is a closure, not a second and weaker one
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestImmediateClosure:
    def test_nothing_a_closure_does_is_skipped(self, person):
        ErasureRequest.objects.all().delete()
        result = request_erasure("account", str(person.pk), origin="admin")
        report = ErasureRequest.objects.get(pk=result["request_id"])
        assert result["state"] == DELETED
        assert revoked_users == [str(person.pk)]
        assert [topic for topic, _ in SEEN] == [
            "user.sessions_revoked", "user.deletion_initiated",
            "gdpr.erasure.requested", "user.deleted",
        ]
        assert {p.get("correlation_id", report.correlation_id) for _, p in SEEN} == {
            report.correlation_id,
        }
        assert ReRegistrationHash.objects.filter(user_id_was=str(person.pk)).count() == 2
        assert report.origin == "admin"
        assert report.closure.trigger == AccountClosureRequest.TRIGGER_PLATFORM
        assert lifecycle.access_state(person.pk) == lifecycle.ACCESS_DELETED

    def test_a_local_provider_still_finds_its_rows_by_email(self, settings, person):
        settings.STAPEL_GDPR = gdpr_conf(
            DATA_OWNERS=["mails"], DATA_OWNERS_VERSION="local-1",
        )

        class ByEmail(GDPRProvider):
            section = "mails"
            found = []

            def export(self, user_id):
                return {}

            def anonymize(self, user_id):
                self.found.append(get_user_model().objects.get(pk=user_id).email)

            def delete(self, user_id):
                pass

        provider = ByEmail()
        gdpr_registry.register(provider)
        try:
            request_erasure("account", str(person.pk))
        finally:
            gdpr_registry._providers.remove(provider)
        assert set(provider.found) == {person.email}
        assert _reports(person)[0].state == DELETED

    def test_an_open_closure_is_left_to_erase_the_account(self, person):
        closure = gdpr_orchestrator.initiate_closure(person.pk)
        SEEN.clear()
        with pytest.raises(ValueError, match="closure_already_pending"):
            request_erasure("account", str(person.pk))
        closure.refresh_from_db()
        assert closure.status == AccountClosureRequest.STATUS_GRACE
        assert _reports(person) == [] and SEEN == []

    def test_a_legal_hold_refuses_it_and_changes_nothing(self, person):
        LegalHold.objects.create(user_id=person.pk, reason="case")
        with pytest.raises(ValueError, match="legal_hold"):
            request_erasure("account", str(person.pk))
        assert _row(person).is_active
        assert SEEN == [] and _reports(person) == []

    def test_a_hold_also_stops_asking_for_an_erased_account(self, person):
        gdpr_orchestrator.execute_deletion(gdpr_orchestrator.initiate_closure(person.pk))
        LegalHold.objects.create(user_id=person.pk, reason="case")
        response = _post(person)
        assert response.status_code == 409
        assert response.json()["localizable_error"] == "error.409.gdpr.legal_hold"

    def test_processing_switched_off_queues_it(self, settings, person):
        wiring = settings.STAPEL_GDPR
        settings.STAPEL_GDPR = {**wiring, "ACCOUNT_CLOSURE_PROCESSING_ENABLED": False}
        result = request_erasure("account", str(person.pk))
        assert result["state"] == ErasureRequest.STATE_QUEUED
        assert "gdpr.erasure.requested" not in [topic for topic, _ in SEEN]
        assert not _row(person).is_active and _is_on_file(person)

        # Slots, but no deadline: nobody was asked, so nobody is late.
        assert set(ErasurePart.objects.values_list("state", "deadline")) == {("pending", None)}
        assert sweep_deletion_deadlines() == 0

        settings.STAPEL_GDPR = wiring
        process_expired_grace_periods()
        (report,) = _reports(person)
        assert report.state == DELETED and not _is_on_file(person)

    def test_it_cannot_be_cancelled(self, settings, person):
        settings.STAPEL_GDPR = {
            **settings.STAPEL_GDPR, "ACCOUNT_CLOSURE_PROCESSING_ENABLED": False,
        }
        request_erasure("account", str(person.pk))
        with pytest.raises(ValueError, match="no_active_closure"):
            gdpr_orchestrator.cancel_closure(person.pk)

    def test_a_failed_attempt_is_retried_by_the_worker(self, person, monkeypatch):
        with monkeypatch.context() as patch:
            patch.setattr(lifecycle, "erase_identity", lambda user_id: 1 / 0)
            result = request_erasure("account", str(person.pk))
        assert result["state"] == ErasureRequest.STATE_ERASING
        report = _reports(person)[0]
        assert report.closure.erasure_last_error == "primary_identity:ZeroDivisionError"
        AccountClosureRequest.objects.update(erasure_next_attempt_at=timezone.now())
        process_expired_grace_periods()
        report.refresh_from_db()
        assert report.state == DELETED and not _is_on_file(person)

    def test_a_refused_second_redrive_leaves_no_closure(self, person):
        """``(origin, source_request)`` is unique; the losing call rolls back."""
        from django.db import IntegrityError, transaction

        source = _falsely_deleted(person)
        gdpr_orchestrator.request_erasure(
            "account", str(person.pk), origin="admin", source_request=source,
            close_active_account=True,
        )
        _restore(person)
        with pytest.raises(IntegrityError), transaction.atomic():
            gdpr_orchestrator.request_erasure(
                "account", str(person.pk), origin="admin", source_request=source,
                close_active_account=True,
            )
        assert AccountClosureRequest.objects.count() == 1
        assert _row(person).is_active

    def test_the_same_key_twice_is_one_erasure(self, person):
        first = request_erasure("account", str(person.pk), idempotency_key="k")
        assert request_erasure("account", str(person.pk), idempotency_key="k") == first
        assert AccountClosureRequest.objects.count() == 1

    def test_other_subjects_are_not_touched(self, person):
        result = request_erasure("recording", str(person.pk))
        assert _is_on_file(person) and _row(person).is_active
        assert ErasureRequest.objects.get(pk=result["request_id"]).closure is None


@pytest.mark.django_db
class TestEndpoint:
    def test_an_account_on_file_is_sent_to_the_closure(self, person):
        response = _post(person)
        assert response.status_code == 400
        assert response.json()["localizable_error"] == "error.400.gdpr.unknown_subject_type"
        assert _reports(person) == [] and SEEN == []
        assert _row(person).is_active

    def test_a_key_that_is_no_user_id_is_accepted_as_before(self, person):
        response = _staff_client().post(
            "/gdpr/api/v1/erasures",
            {"subject_type": "account", "subject_key": "external-1"}, format="json",
        )
        assert response.status_code == 202


# ---------------------------------------------------------------------------
# The row is measured when the report is written
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestMeasured:
    def _open_without_closure(self, person):
        """An erasure 0.10.1 opened, still waiting for its owners."""
        report = ErasureRequest.objects.create(
            subject_type="account", subject_key=str(person.pk),
            state=ErasureRequest.STATE_ERASING, correlation_id=str(uuid.uuid4()),
        )
        for owner in ("recordings", "billing"):
            report.parts.create(owner=owner, deadline=timezone.now() + timedelta(hours=1))
        return report

    def test_one_opened_by_an_earlier_release_does_not_complete(self, person):
        report = self._open_without_closure(person)
        for owner in ("recordings", "billing"):
            gdpr_orchestrator.mark_section_erased(report.correlation_id, owner)
        sweep_deletion_deadlines()
        report.refresh_from_db()
        assert report.state == ErasureRequest.STATE_ERASING
        # Nor is an account that may be in use erased behind its back.
        assert _is_on_file(person) and _row(person).is_active

        gdpr_orchestrator.request_erasure(
            "account", str(person.pk), origin="admin", source_request=report,
            close_active_account=True,
        )
        sweep_deletion_deadlines()
        report.refresh_from_db()
        assert report.state == DELETED and not _is_on_file(person)

    def test_a_row_written_back_while_owners_were_awaited(self, person):
        ANSWERING.discard("billing")
        gdpr_orchestrator.execute_deletion(gdpr_orchestrator.initiate_closure(person.pk))
        (report,) = _reports(person)
        assert report.closure.identity_erased_at and not _is_on_file(person)
        _restore(person)
        get_user_model().objects.filter(pk=person.pk).update(is_active=False)
        gdpr_orchestrator.mark_section_erased(report.correlation_id, "billing")
        report.refresh_from_db()
        assert report.state == DELETED and not _is_on_file(person)

    def test_a_reactivated_one_waits_for_an_operator(self, person):
        ANSWERING.discard("billing")
        gdpr_orchestrator.execute_deletion(gdpr_orchestrator.initiate_closure(person.pk))
        (report,) = _reports(person)
        _restore(person)
        gdpr_orchestrator.mark_section_erased(report.correlation_id, "billing")
        report.refresh_from_db()
        assert report.state == ErasureRequest.STATE_ERASING and _is_on_file(person)

        gdpr_orchestrator.redrive_closure(report.closure_id, erase_active_user=True)
        report.refresh_from_db()
        assert report.state == DELETED and not _is_on_file(person)

    @pytest.mark.parametrize("field, value", [
        ("email", "someone@example.com"), ("username", "deleted-account"),
        ("phone", "+15550001122"),
    ])
    def test_one_field_is_enough(self, person, field, value):
        gdpr_orchestrator.execute_deletion(gdpr_orchestrator.initiate_closure(person.pk))
        get_user_model().objects.filter(pk=person.pk).update(**{field: value})
        assert lifecycle.identity_left(_row(person)) == [field]


def fixed_placeholder(user):
    """A host strategy that writes the same values every time."""
    user.username = f"gone-{user.pk.hex[:12]}"
    user.email = f"gone-{user.pk.hex[:12]}@example.org"
    user.phone = None
    user.is_active = False
    user.save()


def deleting_strategy(user):
    user.delete()


@pytest.mark.django_db
class TestOtherStrategies:
    @pytest.mark.parametrize("way", [_by_client, _by_redrive, _by_requeue])
    @pytest.mark.parametrize("strategy", [
        "delete", f"{__name__}.fixed_placeholder", f"{__name__}.deleting_strategy",
    ])
    def test_erased_then_driven_again(self, settings, person, way, strategy):
        settings.STAPEL_GDPR = {**settings.STAPEL_GDPR, "PRIMARY_IDENTITY_ERASURE": strategy}
        request_erasure("account", str(person.pk))
        assert _reports(person)[-1].state == DELETED
        way(person)
        report = _reports(person)[-1]
        assert (report.state, report.closure) == (DELETED, None)

    def test_a_restored_row_is_not_taken_for_the_placeholder(self, settings, person):
        settings.STAPEL_GDPR = {
            **settings.STAPEL_GDPR,
            "PRIMARY_IDENTITY_ERASURE": f"{__name__}.fixed_placeholder",
        }
        request_erasure("account", str(person.pk))
        _restore(person)
        # Also one saved after the account had been deactivated.
        get_user_model().objects.filter(pk=person.pk).update(is_active=False)
        assert lifecycle.identity_left(_row(person))
        _requeue()
        assert not _is_on_file(person)

    def test_a_strategy_that_does_nothing_never_completes(self, settings, person):
        settings.STAPEL_GDPR = {
            **settings.STAPEL_GDPR, "PRIMARY_IDENTITY_ERASURE": "tests.support.no_op_erasure",
        }
        request_erasure("account", str(person.pk))
        _sweeps()
        (report,) = _reports(person)
        assert report.state != DELETED and _is_on_file(person)


# ---------------------------------------------------------------------------
# After a backup restore
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestRestore:
    def test_the_account_and_its_owners_rows_are_erased_again(self, person):
        """Owner rows are stand-ins held here, keyed by account."""
        rows = {"recordings": {str(person.pk)}, "billing": {str(person.pk)}}

        def erase(event):
            for held in rows.values():
                held.discard(event.payload["subject_key"])

        subscribe_action("gdpr.erasure.requested", erase)  # inert for other accounts
        gdpr_orchestrator.execute_deletion(gdpr_orchestrator.initiate_closure(person.pk))
        source = _reports(person)[0]
        assert source.outcome == COMPLETE and not any(rows.values())

        _restore(person)
        for held in rows.values():
            held.add(str(person.pk))
        assert _is_on_file(person) and _row(person).is_active
        revoked_users.clear()

        assert "re-queued 1 erasure" in _requeue()
        assert rows == {"recordings": set(), "billing": set()}
        clone = ErasureRequest.objects.get(source_request=source)
        assert (clone.state, clone.outcome) == (DELETED, COMPLETE)
        assert set(clone.parts.values_list("owner", flat=True)) == {"recordings", "billing"}
        assert not _is_on_file(person) and not _row(person).is_active
        assert revoked_users == [str(person.pk)]

    def test_running_it_twice_erases_nothing_twice(self, person):
        gdpr_orchestrator.execute_deletion(gdpr_orchestrator.initiate_closure(person.pk))
        _restore(person)
        _requeue()
        tombstone = _row(person).username
        _requeue()
        assert _row(person).username == tombstone
        assert AccountClosureRequest.objects.count() == 2

    def test_an_account_it_could_not_erase_fails_the_command(self, settings, person):
        gdpr_orchestrator.execute_deletion(gdpr_orchestrator.initiate_closure(person.pk))
        _restore(person)
        LegalHold.objects.create(user_id=person.pk, reason="case")
        with pytest.raises(CommandError, match="1 account"):
            _requeue()

    def test_a_missing_revocation_seam_does_not_stop_the_others(self, settings, person):
        gdpr_orchestrator.execute_deletion(gdpr_orchestrator.initiate_closure(person.pk))
        _restore(person)
        ANSWERING.clear()
        rec = gdpr_orchestrator.request_erasure("recording", "rec-1")
        gdpr_orchestrator.mark_section_erased(rec.correlation_id, "recordings")
        from stapel_gdpr.errors import SessionRevocationUnavailable
        from unittest import mock

        with mock.patch.object(
            lifecycle, "revoke_sessions", side_effect=SessionRevocationUnavailable("none"),
        ), pytest.raises(CommandError, match="1 account"):
            _requeue()
        assert ErasureRequest.objects.filter(source_request=rec).exists()
        assert _row(person).is_active  # rolled back


# ---------------------------------------------------------------------------
# The audit
# ---------------------------------------------------------------------------


def _audit(*args):
    out, err = StringIO(), StringIO()
    code = 0
    try:
        call_command("gdpr_audit_account_identity", *args, stdout=out, stderr=err)
    except SystemExit as stop:
        code = stop.code
    return code, out.getvalue(), err.getvalue()


@pytest.mark.django_db
class TestAudit:
    def test_nothing_to_list(self, person):
        gdpr_orchestrator.execute_deletion(gdpr_orchestrator.initiate_closure(person.pk))
        gdpr_orchestrator.request_erasure("account", "external-1")
        code, out, _ = _audit()
        assert code == 0
        assert "accounts checked: 2; still identify a person: 0" in out

    def test_a_false_report_is_listed_and_redriven(self, person):
        source = _falsely_deleted(person)
        code, out, _ = _audit()
        assert code == 3
        assert f"request={source.pk} account={person.pk} state=deleted" in out
        assert "fields=email,phone,username active=yes last_login=-" in out
        for value in (person.email, person.phone, person.username):
            assert value not in out
        assert (_is_on_file(person), len(_reports(person))) == (True, 1)  # read-only

        assert _audit("--ids-only")[:2] == (3, f"{source.pk}\n")
        _by_redrive(person)
        assert _audit("--ids-only")[:2] == (0, "")

    def test_json(self, person):
        source = _falsely_deleted(person)
        code, out, _ = _audit("--json")
        report = json.loads(out)
        assert code == 3
        assert (report["checked"], report["found"], report["truncated"]) == (1, 1, 0)
        assert report["erasures"][0]["request"] == source.pk
        assert report["erasures"][0]["fields"] == ["email", "phone", "username"]

    def test_one_that_cannot_complete_is_listed_too(self, person):
        TestMeasured()._open_without_closure(person)
        code, out, _ = _audit()
        assert code == 3 and "state=erasing completed=-" in out

    def test_an_open_closure_speaks_for_the_account(self, person):
        _falsely_deleted(person)
        gdpr_orchestrator.initiate_closure(person.pk)
        code, out, _ = _audit()
        assert code == 0 and "left to an open closure: 1" in out

    def test_the_list_is_bounded_and_says_so(self, person, user):
        _falsely_deleted(person)
        _falsely_deleted(user)
        code, out, _ = _audit("--limit", "1")
        assert code == 3
        assert out.count("request=") == 1
        assert "still identify a person: 2 (1 not listed" in out

    def test_queries_do_not_grow_with_the_erasures(
        self, person, user, django_assert_num_queries,
    ):
        _falsely_deleted(person)
        with django_assert_num_queries(6):
            _audit()
        _falsely_deleted(user)
        with django_assert_num_queries(6):
            _audit()
