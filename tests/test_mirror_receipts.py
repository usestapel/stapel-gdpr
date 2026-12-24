"""Erasures and the copies of the user row other services keep.

Two ways to report an erasure complete over a surviving copy: the service was
never declared, or it shares an owner name with a service that answered first.
"""
from datetime import timedelta
from io import StringIO

import pytest
from django.core.checks import ERROR, WARNING
from django.core.management import call_command
from django.utils import timezone

from stapel_core.comm import emit, subscribe_action

from stapel_gdpr import mirrors
from stapel_gdpr.checks import check_identity_mirrors, check_undeclared_mirror_answers
from stapel_gdpr.models import (
    AccountClosureRequest,
    DataOwnerHealth,
    ErasurePart,
    ErasureRequest,
    MirrorHold,
    MirrorReceipt,
)
from stapel_gdpr.orchestrator import gdpr_orchestrator
from stapel_gdpr.owners import data_owner_report
from stapel_gdpr.tasks import process_expired_grace_periods, sweep_deletion_deadlines
from tests.support import gdpr_conf

DELETED = ErasureRequest.STATE_DELETED
ERASING = ErasureRequest.STATE_ERASING
BARE = "identity_mirror"

#: Mirroring services running in this test: name -> how they answer.
#: ``owner``: the name core registered them under; ``service``: the envelope's.
FLEET: dict[str, dict] = {}


def _answer(topic, payload):
    for mirror in FLEET.values():
        if mirror.get("fails"):
            continue
        emit(topic, {"owner": mirror["owner"], **payload}, service=mirror["service"] or None)


subscribe_action("gdpr.erasure.requested", lambda event: _answer(
    "gdpr.section.erased", {"correlation_id": event.payload["correlation_id"]},
))
subscribe_action("gdpr.owner.probe", lambda event: _answer(
    "gdpr.owner.alive", {"subject_types": ["account"]},
))


@pytest.fixture(autouse=True)
def _fleet():
    FLEET.clear()
    yield
    FLEET.clear()


def _run(name, *, owner=None, service=None, fails=False):
    """A mirror on stapel-core 0.81+; pass *owner* for another shape."""
    FLEET[name] = {
        "owner": owner or f"{BARE}:{name}",
        "service": name if service is None else service,
        "fails": fails,
    }


def _inventory(settings, *owners, version="mirror-1", **conf):
    settings.STAPEL_GDPR = gdpr_conf(
        DATA_OWNERS=list(owners), DATA_OWNERS_VERSION=version, **conf,
    )


def _erase(subject="7d0f4d2e-0000-4000-8000-000000000001"):
    return _fresh(gdpr_orchestrator.request_erasure("account", subject))


def _fresh(obj):
    obj.refresh_from_db()
    return obj


def _receipt(erasure, owner, service="", receipt_id="r"):
    emit("gdpr.section.erased", {
        "correlation_id": erasure.correlation_id, "owner": owner, "receipt_id": receipt_id,
    }, service=service or None)
    return _fresh(erasure)


def _expire(erasure):
    erasure.parts.exclude(state=ErasurePart.STATE_DONE).update(
        deadline=timezone.now() - timedelta(minutes=1),
    )
    sweep_deletion_deadlines()
    return _fresh(erasure)


def _redrive():
    out = StringIO()
    call_command("gdpr_redrive_timeouts", stdout=out)
    return out.getvalue()


def _ids(results):
    return [r.id for r in results]


# ---------------------------------------------------------------------------
# One name per service: nothing changes
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestOwnNames:
    def test_each_service_closes_its_own_part(self, settings):
        _inventory(settings, f"{BARE}:chat", f"{BARE}:profiles")
        erasure = _erase()
        _receipt(erasure, f"{BARE}:chat", "chat", "c-1")
        assert erasure.state == ERASING
        assert erasure.unreceipted_owners == [f"{BARE}:profiles"]
        assert erasure.parts.get(owner=f"{BARE}:chat").receipt_id == "c-1"
        _receipt(erasure, f"{BARE}:profiles", "profiles")
        assert erasure.state == DELETED
        assert erasure.outcome == ErasureRequest.OUTCOME_COMPLETE
        assert erasure.mirror_problems == []

    def test_the_owner_name_wins_over_the_envelope(self, settings):
        """STAPEL_SERVICE_NAME names the owner, SERVICE_NAME the envelope."""
        _inventory(settings, f"{BARE}:chat")
        assert _receipt(_erase(), f"{BARE}:chat", "svc-chat-api").state == DELETED

    def test_an_empty_envelope_does_not_matter(self, settings):
        _inventory(settings, f"{BARE}:chat")
        assert _receipt(_erase(), f"{BARE}:chat").state == DELETED

    def test_an_old_core_that_names_itself_in_the_envelope_only(self, settings):
        _inventory(settings, f"{BARE}:chat", f"{BARE}:profiles")
        erasure = _receipt(_erase(), BARE, "chat")
        assert erasure.unreceipted_owners == [f"{BARE}:profiles"]

    def test_entity_erasures_are_not_concerned(self, settings):
        _inventory(
            settings, {"name": "recordings", "subject_types": ["recording"]}, BARE,
        )
        settings.STAPEL_GDPR["IDENTITY_MIRRORS"] = ["chat", "profiles"]
        erasure = gdpr_orchestrator.request_erasure("recording", "rec-1")
        _receipt(erasure, "recordings")
        assert erasure.state == DELETED
        assert erasure.outcome == ErasureRequest.OUTCOME_COMPLETE


# ---------------------------------------------------------------------------
# One name for several services
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestSharedName:
    @pytest.fixture
    def shared(self, settings):
        _inventory(settings, BARE, IDENTITY_MIRRORS=["chat", "profiles"])

    def test_the_first_receipt_does_not_close_the_part(self, shared):
        erasure = _receipt(_erase(), BARE, "chat")
        assert erasure.state == ERASING
        assert erasure.parts.get().state == ErasurePart.STATE_PENDING
        assert erasure.mirror_problems == [f"{BARE}: no receipt from profiles"]
        _receipt(erasure, BARE, "profiles")
        assert erasure.state == DELETED
        assert erasure.outcome == ErasureRequest.OUTCOME_COMPLETE
        assert sorted(erasure.parts.get().counts) == ["chat", "profiles"]

    def test_receipts_under_own_names_count_for_the_shared_part(self, shared):
        erasure = _receipt(_erase(), f"{BARE}:profiles", "x")
        assert erasure.mirror_problems == [f"{BARE}: no receipt from chat"]
        assert _receipt(erasure, BARE, "Chat").state == DELETED

    def test_a_repeated_receipt_counts_once(self, shared):
        erasure = _erase()
        for n in range(3):
            _receipt(erasure, BARE, "chat", f"r-{n}")
        assert erasure.state == ERASING
        assert MirrorReceipt.objects.get().receipt_id == "r-0"

    def test_a_failed_service_keeps_the_erasure_open_and_named(self, shared):
        _run("chat", owner=BARE)
        _run("profiles", owner=BARE, fails=True)
        erasure = _expire(_erase())
        assert erasure.state == ErasureRequest.STATE_TIMEOUT
        assert erasure.outcome == ErasureRequest.OUTCOME_INCOMPLETE
        assert erasure.mirror_problems == [f"{BARE}: no receipt from profiles"]

        _redrive()
        assert _expire(erasure).state == ErasureRequest.STATE_TIMEOUT
        FLEET["profiles"]["fails"] = False
        _redrive()
        assert _fresh(erasure).state == DELETED
        assert erasure.outcome == ErasureRequest.OUTCOME_COMPLETE

    def test_a_late_receipt_completes_a_timed_out_erasure(self, shared):
        erasure = _expire(_receipt(_erase(), BARE, "profiles"))
        assert erasure.state == ErasureRequest.STATE_TIMEOUT
        assert _receipt(erasure, BARE, "chat").state == DELETED

    def test_a_receipt_without_a_sender_closes_nothing(self, shared):
        erasure = _erase()
        _receipt(erasure, BARE)
        _receipt(erasure, BARE)
        assert erasure.state == ERASING
        assert f"{BARE}: a receipt does not say which service sent it" in erasure.mirror_problems
        _receipt(erasure, BARE, "chat")
        assert _receipt(erasure, BARE, "profiles").state == DELETED

    @pytest.mark.parametrize("owner", [BARE, f"{BARE}:users"])
    def test_without_a_list_of_services_no_receipt_is_enough(self, settings, owner):
        """``users`` is what core calls every service that has no name."""
        _inventory(settings, owner)
        erasure = _receipt(_erase(), owner, "" if owner != BARE else "chat")
        assert erasure.state == ERASING
        assert erasure.outcome != ErasureRequest.OUTCOME_COMPLETE
        assert any("IDENTITY_MIRRORS" in p for p in erasure.mirror_problems)

    def test_the_fallback_name_is_a_service_once_it_is_listed(self, settings):
        _inventory(settings, f"{BARE}:users", IDENTITY_MIRRORS=["users"])
        assert _receipt(_erase(), f"{BARE}:users").state == DELETED

    def test_a_part_closed_by_the_previous_release_is_opened_again(self, shared):
        erasure = _erase()
        erasure.parts.update(
            state=ErasurePart.STATE_DONE, receipt_id="old", receipt_at=timezone.now(),
        )
        _receipt(erasure, BARE, "chat")
        assert erasure.state == ERASING
        assert erasure.unanswered_owners == [BARE]
        assert MirrorReceipt.objects.get(service="").receipt_id == "old"
        assert _receipt(erasure, BARE, "profiles").state == DELETED

    def test_the_registry_moves_to_own_names_while_a_request_is_open(self, settings):
        _inventory(settings, BARE)
        erasure = _receipt(_erase(), f"{BARE}:chat", "chat")
        assert erasure.state == ERASING

        _inventory(settings, f"{BARE}:chat", f"{BARE}:profiles")
        _receipt(erasure, f"{BARE}:chat", "chat")
        assert erasure.state == ERASING
        assert erasure.unreceipted_owners == [BARE, f"{BARE}:profiles"]
        _receipt(erasure, f"{BARE}:profiles", "profiles")
        assert erasure.state == DELETED
        assert erasure.outcome == ErasureRequest.OUTCOME_COMPLETE

    def test_the_escape_hatch_still_says_incomplete(self, settings):
        _inventory(settings, BARE, ALLOW_ERASURE_WITHOUT_RECEIPTS=True)
        erasure = _receipt(_erase(), BARE, "chat")
        assert (erasure.state, erasure.completeness_waived) == (DELETED, True)
        assert erasure.outcome == ErasureRequest.OUTCOME_INCOMPLETE

    def test_a_local_provider_under_a_shared_name(self, settings, user, fake_provider):
        fake_provider.section = BARE
        _inventory(settings, BARE, IDENTITY_MIRRORS=["chat"])
        settings.SERVICE_NAME = "chat"
        closure = gdpr_orchestrator.initiate_closure(user.pk)
        gdpr_orchestrator.execute_deletion(closure)
        assert closure.status == AccountClosureRequest.STATUS_DELETED
        assert set(closure.erasure.mirror_receipts.values_list("service", flat=True)) == {"chat"}


# ---------------------------------------------------------------------------
# A mirror nobody declared
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestUndeclared:
    def test_a_receipt_from_an_undeclared_mirror_holds_the_erasure(self, settings):
        _inventory(settings, "auth", f"{BARE}:chat")
        _run("chat")
        _run("profiles")
        erasure = _receipt(_erase(), "auth")
        assert erasure.unreceipted_owners == []
        assert erasure.state == ERASING
        assert len(erasure.mirror_problems) == 1
        assert erasure.mirror_problems[0].endswith(f": {BARE}:profiles")

    def test_declaring_it_lets_the_stored_receipt_count(self, settings):
        _inventory(settings, "auth")
        erasure = _receipt(_erase(), f"{BARE}:profiles", "profiles", "p-1")
        _receipt(erasure, "auth")
        assert erasure.state == ERASING

        _inventory(settings, "auth", f"{BARE}:profiles")
        sweep_deletion_deadlines()
        assert _fresh(erasure).state == DELETED
        assert erasure.parts.get(owner=f"{BARE}:profiles").receipt_id == "p-1"
        assert erasure.outcome == ErasureRequest.OUTCOME_COMPLETE

    def test_an_alive_answer_alone_holds_the_erasure(self, settings):
        """Its erasure handler fails, so no receipt ever names it."""
        _inventory(settings, "auth")
        _run("profiles", fails=False)
        gdpr_orchestrator.probe_data_owners()
        FLEET["profiles"]["fails"] = True
        erasure = _receipt(_erase(), "auth")
        assert erasure.state == ERASING
        assert erasure.mirror_problems[0].endswith(f": {BARE}:profiles")

        # Declared: it has a part now, is waited for, and asked again.
        _inventory(settings, "auth", f"{BARE}:profiles")
        sweep_deletion_deadlines()
        assert _fresh(erasure).unanswered_owners == [f"{BARE}:profiles"]
        assert _expire(erasure).state == ErasureRequest.STATE_TIMEOUT
        FLEET["profiles"]["fails"] = False
        _redrive()
        assert _fresh(erasure).state == DELETED

    def test_an_old_alive_answer_holds_nothing(self, settings):
        _inventory(settings, "auth")
        for owner in (BARE, f"{BARE}:gone"):
            DataOwnerHealth.objects.create(
                owner=owner, last_alive_at=timezone.now() - timedelta(hours=49),
            )
        assert _receipt(_erase(), "auth").state == DELETED

    def test_a_receipt_after_completion_flags_the_report(self, settings):
        _inventory(settings, "auth")
        erasure = _receipt(_erase(), "auth")
        assert erasure.outcome == ErasureRequest.OUTCOME_COMPLETE
        _receipt(erasure, f"{BARE}:profiles", "profiles")
        assert erasure.state == DELETED
        assert erasure.outcome == ErasureRequest.OUTCOME_INCOMPLETE
        assert f"{BARE}:profiles" in erasure.mirror_problems[0]

    def test_a_listed_service_without_an_owner_holds_the_erasure(self, settings):
        _inventory(settings, "auth", f"{BARE}:chat", IDENTITY_MIRRORS=["chat", "my_profiles"])
        erasure = _erase()
        _receipt(erasure, "auth")
        _receipt(erasure, f"{BARE}:chat")
        assert erasure.state == ERASING
        assert erasure.mirror_problems[0].endswith(f": {BARE}:my-profiles")

    def test_this_process_mirrors_without_being_declared(self, settings, monkeypatch):
        monkeypatch.setattr(
            "stapel_core.gdpr.registered_gdpr_owners", lambda: {f"{BARE}:here": ("account",)},
        )
        _inventory(settings, "auth")
        assert mirrors.undeclared_mirrors(data_owner_report()) == {"here": "registered"}

    def test_the_status_endpoint_names_the_service(self, settings, authed_client, user):
        user.is_staff = True
        user.save()
        _inventory(settings, "auth")
        erasure = _receipt(_erase(), f"{BARE}:profiles", "profiles")
        response = authed_client.get(f"/gdpr/api/v1/erasures/{erasure.pk}")
        assert response.status_code == 200
        assert f"{BARE}:profiles" in response.json()["mirror_problems"][0]


# ---------------------------------------------------------------------------
# What ends a hold
# ---------------------------------------------------------------------------


NOT_NAMED = f"{BARE} (service not named)"


@pytest.fixture
def asked():
    """Correlation ids of the erasure announcements, in order."""
    ASKED.clear()
    yield ASKED
    ASKED.clear()


ASKED: list[str] = []
subscribe_action(
    "gdpr.erasure.requested", lambda event: ASKED.append(event.payload["correlation_id"]),
)


@pytest.mark.django_db
class TestHold:
    def test_asking_again_does_not_release_an_unnamed_sender(self, settings):
        _inventory(settings, "auth", f"{BARE}:chat")
        erasure = _receipt(_erase(), f"{BARE}:users")
        _receipt(erasure, "auth")
        assert _expire(erasure).state == ErasureRequest.STATE_TIMEOUT
        _receipt(erasure, f"{BARE}:chat", "chat")
        assert erasure.unreceipted_owners == []
        _redrive()
        for _ in range(2):
            sweep_deletion_deadlines()
        assert _fresh(erasure).state != DELETED
        assert erasure.outcome != ErasureRequest.OUTCOME_COMPLETE
        assert erasure.mirror_problems[0].endswith(f": {NOT_NAMED}")

    def test_a_silent_owner_asked_again_does_not_release_it_either(self, settings):
        _inventory(settings, "auth", f"{BARE}:chat")
        erasure = _expire(_receipt(_receipt(_erase(), BARE), "auth"))
        _run("chat")
        _redrive()
        assert _fresh(erasure).unreceipted_owners == []
        assert erasure.state == ERASING
        assert erasure.mirror_problems[0].endswith(f": {NOT_NAMED}")

    def test_a_new_inventory_opens_a_part_and_asks(self, settings, asked):
        _inventory(settings, "auth")
        erasure = _receipt(_receipt(_erase(), BARE), "auth")
        assert len(asked) == 1
        _inventory(settings, "auth", f"{BARE}:profiles", version="mirror-2")
        sweep_deletion_deadlines()
        assert _fresh(erasure).unanswered_owners == [f"{BARE}:profiles"]
        assert erasure.mirror_holds.count() == 0
        assert asked == [erasure.correlation_id] * 2
        sweep_deletion_deadlines()
        assert len(asked) == 2
        assert _receipt(erasure, f"{BARE}:profiles", "profiles").state == DELETED
        assert erasure.outcome == ErasureRequest.OUTCOME_COMPLETE

    def test_an_owner_declared_since_that_answers_at_once(self, settings):
        """Its receipt arrives inside the evaluation that asked for it."""
        _inventory(settings, "auth")
        erasure = _receipt(_receipt(_erase(), BARE), "auth")
        _run("profiles")
        _inventory(settings, "auth", f"{BARE}:profiles", version="mirror-2",
                   SUBPROCESSORS=[{"name": "p", "window_days": 30}])
        sweep_deletion_deadlines()
        assert _fresh(erasure).state == DELETED
        assert erasure.obligations.count() == 1

    def test_an_owner_that_cannot_be_asked_is_asked_after_its_deadline(self, settings):
        _inventory(settings, "auth")
        erasure = _receipt(_receipt(_erase(), BARE), "auth")
        _inventory(settings, "auth", f"{BARE}:profiles", version="mirror-2")
        RAISING.append("profiles")
        try:
            sweep_deletion_deadlines()
        finally:
            RAISING.clear()
        assert _fresh(erasure).unanswered_owners == [f"{BARE}:profiles"]
        assert _expire(erasure).state == ErasureRequest.STATE_TIMEOUT
        _run("profiles")
        _redrive()
        assert _fresh(erasure).state == DELETED

    def test_the_own_name_receipt_may_come_before_any_deadline(self, settings):
        _inventory(settings, "auth", f"{BARE}:chat")
        erasure = _receipt(_receipt(_erase(), f"{BARE}:users"), "auth")
        _receipt(erasure, f"{BARE}:chat", "chat")
        assert erasure.state == ERASING
        _inventory(settings, "auth", f"{BARE}:chat", f"{BARE}:profiles", version="mirror-2")
        assert _receipt(erasure, f"{BARE}:profiles", "profiles").state == DELETED
        assert erasure.outcome == ErasureRequest.OUTCOME_COMPLETE

    def test_the_same_version_releases_nothing(self, settings):
        """The version is what tells that an operator corrected the inventory."""
        _inventory(settings, "auth")
        erasure = _receipt(_receipt(_erase(), BARE), "auth")
        _inventory(settings, "auth", f"{BARE}:profiles")
        assert _receipt(erasure, f"{BARE}:profiles", "profiles").state == ERASING
        assert "DATA_OWNERS_VERSION" in erasure.mirror_problems[0]

    def test_a_timed_out_request_goes_on_by_itself(self, settings):
        _inventory(settings, "auth", f"{BARE}:chat")
        erasure = _expire(_receipt(_receipt(_erase(), BARE), "auth"))
        _receipt(erasure, f"{BARE}:chat", "chat")
        assert erasure.state == ErasureRequest.STATE_TIMEOUT
        _inventory(settings, "auth", f"{BARE}:chat", version="mirror-2")
        sweep_deletion_deadlines()
        assert _fresh(erasure).state == DELETED

    def test_a_service_still_unnamed_under_the_new_inventory_holds_again(self, settings):
        _inventory(settings, "auth", f"{BARE}:chat")
        erasure = _receipt(_receipt(_erase(), BARE), "auth")
        _inventory(settings, "auth", f"{BARE}:chat", f"{BARE}:profiles", version="mirror-2")
        _receipt(erasure, BARE)
        _receipt(erasure, f"{BARE}:chat", "chat")
        assert _receipt(erasure, f"{BARE}:profiles", "profiles").state == ERASING
        assert erasure.mirror_holds.get().registry_version == "mirror-2"

    def test_time_does_not_release_a_known_mirror(self, settings):
        _inventory(settings, "auth")
        _run("profiles", fails=False)
        gdpr_orchestrator.probe_data_owners()
        FLEET["profiles"]["fails"] = True
        erasure = _receipt(_erase(), "auth")
        hold = erasure.mirror_holds.get()
        assert (hold.service, hold.reason, hold.registry_version) == (
            "profiles", MirrorHold.REASON_ALIVE, "mirror-1",
        )
        DataOwnerHealth.objects.update(last_alive_at=timezone.now() - timedelta(hours=49))
        sweep_deletion_deadlines()
        assert _fresh(erasure).state == ERASING
        assert erasure.mirror_problems[0].endswith(f": {BARE}:profiles")

        _inventory(settings, "auth", f"{BARE}:profiles", version="mirror-2")
        sweep_deletion_deadlines()
        assert _fresh(erasure).unanswered_owners == [f"{BARE}:profiles"]
        assert _receipt(erasure, f"{BARE}:profiles", "profiles").state == DELETED

    def test_a_hold_is_taken_when_the_request_opens(self, settings):
        """The answer may age out before anybody looks at the request again."""
        _inventory(settings, "auth")
        _run("profiles")
        gdpr_orchestrator.probe_data_owners()
        FLEET.clear()
        erasure = _erase()
        DataOwnerHealth.objects.update(last_alive_at=timezone.now() - timedelta(hours=49))
        assert _receipt(erasure, "auth").state == ERASING

    def test_an_answer_given_while_the_request_was_open_does_not_age_out(self, settings):
        _inventory(settings, "auth")
        erasure = _erase()
        _run("profiles")
        gdpr_orchestrator.probe_data_owners()
        DataOwnerHealth.objects.update(last_alive_at=timezone.now() - timedelta(hours=49))
        ErasureRequest.objects.update(requested_at=timezone.now() - timedelta(hours=60))
        assert _receipt(_fresh(erasure), "auth").state == ERASING

    @pytest.fixture
    def held_by_profiles(self, settings):
        """``profiles`` answered the probe once and has been silent for 49 hours."""
        _inventory(settings, "auth")
        _run("profiles")
        gdpr_orchestrator.probe_data_owners()
        FLEET.clear()
        erasure = _receipt(_erase(), "auth")
        DataOwnerHealth.objects.update(last_alive_at=timezone.now() - timedelta(hours=49))
        return erasure

    def test_another_version_does_not_release_a_named_mirror(self, settings, held_by_profiles):
        _inventory(settings, "auth", "billing", version="mirror-2")
        sweep_deletion_deadlines()
        assert _fresh(held_by_profiles).state == ERASING
        assert held_by_profiles.mirror_holds.get().service == "profiles"
        assert held_by_profiles.mirror_problems[0].endswith(f": {BARE}:profiles")

        _inventory(settings, "auth", f"{BARE}:profiles", version="mirror-3")
        assert _receipt(held_by_profiles, f"{BARE}:profiles").state == DELETED
        assert held_by_profiles.outcome == ErasureRequest.OUTCOME_COMPLETE

    def test_a_listed_service_taken_off_the_list_still_holds(self, settings):
        _inventory(settings, "auth", IDENTITY_MIRRORS=["profiles"])
        erasure = _receipt(_erase(), "auth")
        _inventory(settings, "auth", version="mirror-2")
        sweep_deletion_deadlines()
        assert _fresh(erasure).state == ERASING

    def test_its_receipt_counts_only_once_it_is_declared(self, settings, held_by_profiles):
        _receipt(held_by_profiles, f"{BARE}:profiles")
        _inventory(settings, "auth", version="mirror-2")
        sweep_deletion_deadlines()
        assert _fresh(held_by_profiles).state == ERASING
        _inventory(settings, "auth", f"{BARE}:profiles", version="mirror-3")
        sweep_deletion_deadlines()
        assert _fresh(held_by_profiles).state == DELETED

    @pytest.mark.parametrize("timed_out", [False, True])
    def test_a_mirror_gone_for_good_is_left_to_the_waiver(
        self, settings, held_by_profiles, timed_out,
    ):
        _inventory(settings, "auth", version="mirror-2", ALLOW_ERASURE_WITHOUT_RECEIPTS=True)
        if timed_out:
            ErasureRequest.objects.update(state=ErasureRequest.STATE_TIMEOUT)
            _redrive()
        else:
            sweep_deletion_deadlines()
        assert _fresh(held_by_profiles).state == DELETED
        assert held_by_profiles.completeness_waived is True
        assert held_by_profiles.outcome == ErasureRequest.OUTCOME_INCOMPLETE

    def test_the_waiver_still_says_incomplete(self, settings):
        _inventory(settings, "auth", ALLOW_ERASURE_WITHOUT_RECEIPTS=True)
        erasure = _receipt(_receipt(_erase(), BARE), "auth")
        assert (erasure.state, erasure.completeness_waived) == (DELETED, True)
        assert erasure.outcome == ErasureRequest.OUTCOME_INCOMPLETE


@pytest.mark.django_db
class TestMovingToOwnNames:
    """The last answers under the shared name are younger than 48 hours."""

    @pytest.fixture(params=["mirror-1", ""], ids=["this release", "0.10.0"])
    def shared_answer(self, settings, request):
        _inventory(settings, BARE)
        _run("chat", owner=BARE, service="")
        gdpr_orchestrator.probe_data_owners()
        FLEET.clear()
        DataOwnerHealth.objects.update(registry_version=request.param)

    def _own_names(self, settings, **conf):
        _inventory(settings, f"{BARE}:chat", version="mirror-2", **conf)

    def test_it_holds_nothing_once_every_listed_service_is_declared(self, settings, shared_answer):
        self._own_names(settings, IDENTITY_MIRRORS=["chat"])
        assert check_undeclared_mirror_answers(databases=["default"]) == []
        erasure = _erase()
        assert erasure.mirror_holds.count() == 0
        assert _receipt(erasure, f"{BARE}:chat", "chat").state == DELETED

    @pytest.mark.parametrize("listed", [[], ["chat", "profiles"]])
    def test_without_a_complete_list_it_holds(self, settings, shared_answer, listed):
        self._own_names(settings, IDENTITY_MIRRORS=listed)
        assert _receipt(_erase(), f"{BARE}:chat", "chat").state == ERASING
        assert _ids(check_undeclared_mirror_answers(databases=["default"])) == ["gdpr.W026"]

    def test_a_service_still_unnamed_is_found_by_the_next_probe(self, settings, shared_answer):
        self._own_names(settings, IDENTITY_MIRRORS=["chat"])
        _run("other", owner=f"{BARE}:users", service="")
        gdpr_orchestrator.probe_data_owners()
        assert _receipt(_erase(), f"{BARE}:chat", "chat").state == ERASING

    def test_a_named_undeclared_service_is_not_excused(self, settings):
        _inventory(settings, f"{BARE}:chat")
        _run("profiles")
        gdpr_orchestrator.probe_data_owners()
        FLEET.clear()
        self._own_names(settings, IDENTITY_MIRRORS=["chat"])
        assert _receipt(_erase(), f"{BARE}:chat", "chat").state == ERASING


@pytest.mark.django_db
class TestClosure:
    def _closure(self, user):
        closure = gdpr_orchestrator.initiate_closure(user.pk)
        AccountClosureRequest.objects.filter(pk=closure.pk).update(
            grace_ends_at=timezone.now() - timedelta(minutes=1),
        )
        process_expired_grace_periods()
        return _fresh(closure)

    def _next_run(self, closure):
        AccountClosureRequest.objects.filter(pk=closure.pk).update(
            erasure_next_attempt_at=timezone.now(),
        )
        process_expired_grace_periods()
        return _fresh(closure)

    def test_a_closure_waits_for_every_service_behind_the_name(self, settings, user):
        _inventory(settings, BARE, IDENTITY_MIRRORS=["chat", "profiles"])
        _run("chat", owner=BARE)
        _run("profiles", owner=BARE, fails=True)
        closure = self._closure(user)
        assert closure.status == AccountClosureRequest.STATUS_DELETING
        FLEET["profiles"]["fails"] = False
        _expire(closure.erasure)
        assert self._next_run(closure).status == AccountClosureRequest.STATUS_DELETED
        assert closure.completeness_waived is False
        assert closure.erasure.outcome == ErasureRequest.OUTCOME_COMPLETE

    def test_a_retry_does_not_release_an_unnamed_sender(self, settings, user):
        _inventory(settings, f"{BARE}:chat")
        _run("other", owner=f"{BARE}:users", service="")
        closure = self._closure(user)
        _expire(closure.erasure)
        FLEET.clear()
        _run("chat")
        for _ in range(3):
            self._next_run(closure)
        assert closure.status == AccountClosureRequest.STATUS_DELETING
        assert _fresh(closure.erasure).unreceipted_owners == []
        assert closure.erasure_last_error == f"{NOT_NAMED}:NotDeclared"

    def test_a_corrected_host_completes(self, settings, user):
        _inventory(settings, f"{BARE}:chat")
        _run("chat")
        _run("profiles", owner=f"{BARE}:users", service="")
        closure = self._closure(user)
        assert closure.erasure_last_error == f"{NOT_NAMED}:NotDeclared"
        FLEET.clear()
        _inventory(settings, f"{BARE}:chat", f"{BARE}:profiles", version="mirror-2")
        _receipt(closure.erasure, f"{BARE}:profiles", "profiles")
        assert _fresh(closure).status == AccountClosureRequest.STATUS_DELETED
        assert closure.erasure.outcome == ErasureRequest.OUTCOME_COMPLETE

    def test_a_stuck_closure_completes_when_driven_again(self, settings, user):
        _inventory(settings, f"{BARE}:chat", ERASURE_MAX_ATTEMPTS=1)
        _run("chat")
        _run("profiles", owner=f"{BARE}:users", service="")
        closure = self._closure(user)
        self._next_run(closure)
        assert closure.erasure_stuck_at is not None
        gdpr_orchestrator.redrive_closure(closure.pk)
        assert _fresh(closure).status == AccountClosureRequest.STATUS_DELETING

        FLEET.clear()
        _run("chat")
        _run("profiles")
        _inventory(settings, f"{BARE}:chat", f"{BARE}:profiles", version="mirror-2")
        gdpr_orchestrator.redrive_closure(closure.pk)
        assert _fresh(closure).status == AccountClosureRequest.STATUS_DELETED

    def test_nobody_is_asked_while_processing_is_off(self, settings, user, asked):
        _inventory(settings, f"{BARE}:chat")
        closure = self._closure(user)
        _inventory(settings, f"{BARE}:chat", f"{BARE}:profiles", version="mirror-2",
                   ACCOUNT_CLOSURE_PROCESSING_ENABLED=False)
        _receipt(closure.erasure, f"{BARE}:chat", "chat")
        assert len(asked) == 1
        assert _fresh(closure.erasure).unanswered_owners == [f"{BARE}:profiles"]

    def test_an_undeclared_mirror_is_the_reason_on_the_closure(self, settings, user):
        _inventory(settings, f"{BARE}:chat")
        _run("chat")
        _run("profiles")
        closure = self._closure(user)
        assert closure.status == AccountClosureRequest.STATUS_DELETING
        assert closure.erasure_last_error == f"{BARE}:profiles:NotDeclared"
        _inventory(settings, f"{BARE}:chat", f"{BARE}:profiles")
        assert self._next_run(closure).status == AccountClosureRequest.STATUS_DELETED
        assert closure.erasure.outcome == ErasureRequest.OUTCOME_COMPLETE


@pytest.mark.django_db
class TestAlive:
    def test_a_named_sender_is_stored_under_its_own_name(self, settings):
        _inventory(settings, f"{BARE}:chat")
        _run("chat", owner=BARE)
        gdpr_orchestrator.probe_data_owners()
        assert list(DataOwnerHealth.objects.exclude(last_alive_at=None).values_list(
            "owner", flat=True,
        )) == [f"{BARE}:chat"]

    def test_a_declared_shared_owner_still_counts_as_alive(self, settings):
        _inventory(settings, BARE, IDENTITY_MIRRORS=["chat"])
        _run("chat", owner=BARE)
        gdpr_orchestrator.probe_data_owners()
        assert DataOwnerHealth.objects.exclude(last_alive_at=None).count() == 2

    @pytest.mark.parametrize("length", [35, 128, 300])
    def test_a_long_service_name_is_stored(self, settings, length):
        _inventory(settings, BARE)
        _run("long", owner=BARE, service="s" * length)
        gdpr_orchestrator.probe_data_owners()
        assert DataOwnerHealth.objects.filter(
            owner=f"{BARE}:{'s' * length}"[:128], last_alive_at__isnull=False,
        ).exists()

    def test_the_first_answer_is_kept(self, settings):
        _inventory(settings, f"{BARE}:chat")
        _run("chat")
        gdpr_orchestrator.probe_data_owners()
        first = DataOwnerHealth.objects.get().first_alive_at
        assert first is not None
        gdpr_orchestrator.probe_data_owners()
        assert DataOwnerHealth.objects.get().first_alive_at == first

    def test_an_earlier_answer_leaves_the_first_one_unknown(self, settings):
        """Stored by 0.10.0, under the same name or under the shared one."""
        _inventory(settings, f"{BARE}:chat", f"{BARE}:profiles")
        for owner in (f"{BARE}:chat", BARE):
            DataOwnerHealth.objects.create(owner=owner, last_alive_at=timezone.now())
        _run("chat")
        _run("profiles")
        gdpr_orchestrator.probe_data_owners()
        assert not DataOwnerHealth.objects.exclude(first_alive_at=None).exists()


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


class TestConfigurationChecks:
    @pytest.mark.parametrize("owner", [BARE, f"{BARE}:users"])
    def test_w024_a_shared_name_without_the_services(self, settings, owner):
        _inventory(settings, owner)
        [found] = check_identity_mirrors()
        assert (found.id, found.level) == ("gdpr.W024", WARNING)
        assert "no account erasure completes" in found.msg

    def test_w024_a_shared_name_for_two_services(self, settings):
        _inventory(settings, BARE, IDENTITY_MIRRORS=["chat", "profiles"])
        assert _ids(check_identity_mirrors()) == ["gdpr.W024"]

    def test_silent_for_one_service(self, settings):
        _inventory(settings, BARE, IDENTITY_MIRRORS=["chat"])
        assert check_identity_mirrors() == []

    def test_silent_for_own_names_and_without_mirrors(self, settings):
        _inventory(settings, "auth", f"{BARE}:chat", f"{BARE}:profiles")
        assert check_identity_mirrors() == []
        settings.STAPEL_GDPR["IDENTITY_MIRRORS"] = "chat, profiles"
        assert check_identity_mirrors() == []
        _inventory(settings, "auth")
        assert check_identity_mirrors() == []

    def test_e025_a_listed_service_without_an_owner(self, settings):
        _inventory(settings, f"{BARE}:chat", IDENTITY_MIRRORS=["chat", "profiles"])
        [found] = check_identity_mirrors()
        assert (found.id, found.level) == ("gdpr.E025", ERROR)
        assert f"{BARE}:profiles" in found.msg and f"{BARE}:chat" not in found.msg


@pytest.mark.django_db
class TestAnswerCheck:
    def test_w026_names_who_answered(self, settings):
        _inventory(settings, "auth")
        _run("profiles")
        gdpr_orchestrator.probe_data_owners()
        _receipt(_erase(), f"{BARE}:chat", "chat")
        [found] = check_undeclared_mirror_answers(databases=["default"])
        assert (found.id, found.level) == ("gdpr.W026", WARNING)
        assert f"{BARE}:chat, {BARE}:profiles" in found.msg
        assert check_undeclared_mirror_answers() == []

    def test_w026_is_silent_once_declared(self, settings):
        _inventory(settings, "auth")
        _receipt(_erase(), f"{BARE}:chat", "chat")
        _inventory(settings, "auth", f"{BARE}:chat")
        assert check_undeclared_mirror_answers(databases=["default"]) == []


# ---------------------------------------------------------------------------
# Erasures completed by 0.10.0
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestAudit:
    def _completed(self, subject, *owners):
        now = timezone.now()
        erasure = ErasureRequest.objects.create(
            subject_type="account", subject_key=subject, state=DELETED,
            correlation_id=subject, completed_at=now,
        )
        for owner in owners:
            ErasurePart.objects.create(
                request=erasure, owner=owner, state=ErasurePart.STATE_DONE,
                receipt_id=f"{owner}:account:{subject}:{subject}", receipt_at=now,
            )
        return erasure

    def _audit(self, **kwargs):
        out, code = StringIO(), 0
        try:
            call_command("gdpr_audit_mirror_receipts", stdout=out, **kwargs)
        except SystemExit as e:
            code = e.code
        return code, out.getvalue()

    def test_it_lists_both_shapes_and_writes_nothing(
        self, settings, django_assert_max_num_queries,
    ):
        _inventory(settings, "auth", f"{BARE}:chat", f"{BARE}:profiles")
        whole = self._completed("whole", "auth", f"{BARE}:chat", f"{BARE}:profiles")
        absent = self._completed("absent", "auth", f"{BARE}:chat")
        shared = self._completed("shared", "auth", BARE)
        self._completed("other", "auth")
        ErasureRequest.objects.filter(subject_key="other").update(state=ERASING)

        before = list(ErasurePart.objects.values()), list(ErasureRequest.objects.values())
        with django_assert_max_num_queries(10) as queries:
            code, out = self._audit()
        assert not [q for q in queries if not q["sql"].startswith("SELECT")]
        assert before == (list(ErasurePart.objects.values()), list(ErasureRequest.objects.values()))
        assert code == 3
        assert f"request={absent.pk} " in out and "missing=profiles\n" in out
        assert f"request={shared.pk} " in out and "missing=chat,profiles\n" in out
        assert f"request={whole.pk} " not in out
        assert "accounts checked: 3; incomplete: 2; arrival unknown: 0" in out
        assert self._audit(ids_only=True, stderr=StringIO())[1].split() == [str(absent.pk), str(shared.pk)]
        # What a completed request already reports does not change by itself.
        assert shared.outcome == ErasureRequest.OUTCOME_COMPLETE

    def _joined(self, settings, *, first_alive_at):
        """An erasure 0.10.0 completed; ``new`` was declared a day later."""
        _inventory(settings, "auth", f"{BARE}:chat", f"{BARE}:new")
        erasure = self._completed("old", "auth", f"{BARE}:chat")
        old = timezone.now() - timedelta(days=30)
        ErasureRequest.objects.update(requested_at=old, completed_at=old)
        DataOwnerHealth.objects.create(
            owner=f"{BARE}:new", last_alive_at=timezone.now(), first_alive_at=first_alive_at,
        )
        return erasure

    def test_a_service_that_joined_later_is_only_counted(self, settings):
        erasure = self._joined(settings, first_alive_at=timezone.now() - timedelta(days=1))
        code, out = self._audit()
        assert code == 0
        assert "request=" not in out
        assert "first answered here: 1 (--include-before-arrival" in out
        code, out = self._audit(include_before_arrival=True)
        assert code == 0
        assert f"request={erasure.pk} " in out and "missing=new\n" in out

    def test_a_service_known_at_the_time_is_in_the_main_list(self, settings):
        erasure = self._joined(settings, first_alive_at=timezone.now() - timedelta(days=60))
        code, out = self._audit()
        assert code == 3 and f"request={erasure.pk} " in out

    def test_an_unknown_arrival_has_a_section_and_a_code_of_its_own(self, settings):
        erasure = self._joined(settings, first_alive_at=None)
        code, out = self._audit()
        assert code == 4
        head, section = out.split("not known whether")
        assert "request=" not in head and f"request={erasure.pk} " in section
        assert "incomplete: 0; arrival unknown: 1" in out
        assert self._audit(ids_only=True, stderr=StringIO()) == (4, f"{erasure.pk}\n")

    def test_a_shared_name_is_listed_whenever_the_service_arrived(self, settings):
        """Its services may have answered under that name long before."""
        _inventory(settings, f"{BARE}:chat", IDENTITY_MIRRORS=["chat"])
        self._completed("shared", BARE)
        DataOwnerHealth.objects.create(
            owner=f"{BARE}:chat", last_alive_at=timezone.now(), first_alive_at=timezone.now(),
        )
        assert self._audit()[0] == 3

    def test_unknown_services_behind_a_shared_name(self, settings):
        _inventory(settings, BARE)
        self._completed("shared", BARE)
        code, out = self._audit()
        assert code == 3 and "missing=unknown" in out

    def test_nothing_to_find(self, settings):
        _inventory(settings, "auth")
        self._completed("plain", "auth")
        assert self._audit()[0] == 0

    def test_a_listed_request_can_be_driven_again(self, settings):
        """The documented procedure: request_erasure with source_request."""
        from django.db import IntegrityError, transaction

        _inventory(settings, "auth", f"{BARE}:chat", f"{BARE}:profiles")
        source = self._completed("again", "auth", BARE)
        _run("chat")
        _run("profiles")

        def drive():
            return gdpr_orchestrator.request_erasure(
                source.subject_type, source.subject_key,
                workspace_id=source.workspace_id, requested_by=source.requested_by,
                origin=ErasureRequest.ORIGIN_ADMIN, source_request=source,
            )

        again = drive()
        with pytest.raises(IntegrityError), transaction.atomic():
            drive()
        assert self._audit()[0] == 3  # not until it is complete
        assert _receipt(again, "auth").state == DELETED
        assert self._audit()[0] == 0


@pytest.mark.django_db(transaction=True)
def test_a_dead_letter_of_one_mirror_does_not_complete_the_erasure(settings):
    """The default mode: outbox, and a handler that raises on every delivery."""
    from stapel_core.django.outbox.models import OutboxEvent
    from stapel_core.django.outbox.relay import dispatch_pending

    settings.STAPEL_COMM = {"OUTBOX_ENABLED": True, "ACTION_TRANSPORT": "inprocess"}
    _inventory(settings, BARE, IDENTITY_MIRRORS=["chat", "profiles"])
    _run("chat", owner=BARE)
    RAISING.append("profiles")
    try:
        erasure = _erase()
        for _ in range(3):
            OutboxEvent.objects.filter(dispatched_at=None).update(next_attempt_at=timezone.now())
            dispatch_pending()
        assert OutboxEvent.objects.filter(
            topic="gdpr.erasure.requested", dispatched_at=None, attempts__gte=3,
        ).exists()
    finally:
        RAISING.clear()
    _fresh(erasure)
    assert MirrorReceipt.objects.get().service == "chat"
    assert erasure.state == ERASING
    assert erasure.mirror_problems == [f"{BARE}: no receipt from profiles"]


RAISING: list[str] = []


def _raise(event):
    if RAISING:
        raise RuntimeError("mirror not erased")


subscribe_action("gdpr.erasure.requested", _raise)
