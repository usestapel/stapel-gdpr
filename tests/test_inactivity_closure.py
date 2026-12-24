"""Automatic closure by inactivity: opt-in, warned first, never on a guess."""
import logging
import random
import re
import subprocess
import sys
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from django.utils import timezone

from stapel_gdpr import checks
from stapel_gdpr.models import AccountClosureRequest, LegalHold
from stapel_gdpr.orchestrator import gdpr_orchestrator
from stapel_gdpr.tasks import (
    check_inactive_accounts,
    get_gdpr_beat_schedule,
    process_expired_grace_periods,
)
from tests.support import gdpr_conf
from tests.test_lifecycle import captured_cancellation_events  # noqa: F401 - fixture

KEY = "gdpr-inactivity-checker"
DAY = timedelta(days=1)
START = datetime(2026, 1, 1, 3, 0, tzinfo=timezone.get_fixed_timezone(0))

#: What the provider and the veto below answer, by user id.
measured: dict = {}
kept: dict = {}


def last_activity(user):
    """A deployment that knows of nothing but the sign-in, unless told."""
    answer = measured.get(str(user.pk), user.last_login)
    if isinstance(answer, Exception):
        raise answer
    return answer


def veto(user):
    answer = kept.get(str(user.pk), False)
    if isinstance(answer, Exception):
        raise answer
    return answer


@pytest.fixture(autouse=True)
def _fresh():
    from stapel_core.bus import get_bus

    measured.clear()
    kept.clear()
    get_bus().events.clear()


@pytest.fixture
def clock(monkeypatch):
    """A clock the test moves: ``clock.now``."""
    class Clock:
        now = START

    monkeypatch.setattr("django.utils.timezone.now", lambda: Clock.now)
    return Clock


@pytest.fixture
def enabled(settings):
    settings.STAPEL_GDPR = gdpr_conf(
        INACTIVITY_CLOSURE_ENABLED=True,
        INACTIVITY_ACTIVITY_PROVIDER="tests.test_inactivity_closure.last_activity",
        INACTIVITY_CLOSURE_VETO="tests.test_inactivity_closure.veto",
    )
    return settings


def make_user(idle_days=None, **fields):
    from django.contrib.auth import get_user_model

    User = get_user_model()
    name = uuid.uuid4().hex[:12]
    fields.setdefault("email", f"{name}@example.com")
    last_login = None if idle_days is None else timezone.now() - idle_days * DAY
    return User.objects.create(username=f"u-{name}", last_login=last_login, **fields)


def letters(user, kind="gdpr.inactivity_warning"):
    from stapel_core.bus import get_bus

    return [
        e.payload["variables"] for e in get_bus().events
        if e.payload.get("notification_type") == kind and e.payload["email"] == user.email
    ]


def is_closed(user) -> bool:
    user.refresh_from_db()
    closure = AccountClosureRequest.objects.filter(
        user_id=user.pk, status=AccountClosureRequest.STATUS_GRACE,
    ).exists()
    assert closure is not user.is_active
    return closure


def run_for(clock, days):
    """One run now and one on each of the following days."""
    check_inactive_accounts()
    for _ in range(days):
        clock.now += DAY
        check_inactive_accounts()


class TestSchedule:
    def test_not_scheduled_by_default(self):
        assert KEY not in get_gdpr_beat_schedule()

    @pytest.mark.parametrize("value, scheduled", [
        (True, True), ("yes", True), (False, False), ("maybe", False), ("", False),
    ])
    def test_follows_the_setting(self, settings, value, scheduled):
        settings.STAPEL_GDPR = gdpr_conf(INACTIVITY_CLOSURE_ENABLED=value)
        assert (KEY in get_gdpr_beat_schedule()) is scheduled

    def test_environment_variable_enables_it(self, monkeypatch, settings):
        settings.STAPEL_GDPR = gdpr_conf()
        monkeypatch.setenv("INACTIVITY_CLOSURE_ENABLED", "true")
        assert KEY in get_gdpr_beat_schedule()

    @pytest.mark.parametrize("call, scheduled", [
        ("get_gdpr_beat_schedule()", False),
        ("get_gdpr_beat_schedule(inactivity_closure=True)", True),
    ])
    def test_inside_the_settings_module(self, tmp_path, call, scheduled):
        """The usual place of the call; no setting can be read there yet."""
        (tmp_path / "host_settings.py").write_text(
            "from stapel_gdpr.tasks import get_gdpr_beat_schedule\n"
            "SECRET_KEY = 'x' * 60\n"
            "STAPEL_GDPR = {'INACTIVITY_CLOSURE_ENABLED': True}\n"
            f"CELERY_BEAT_SCHEDULE = {call}\n"
        )
        script = (
            f"import sys; sys.path.insert(0, {str(tmp_path)!r})\n"
            "import os; os.environ['DJANGO_SETTINGS_MODULE'] = 'host_settings'\n"
            "from django.conf import settings\n"
            f"early = {KEY!r} in settings.CELERY_BEAT_SCHEDULE\n"
            "from stapel_gdpr.tasks import get_gdpr_beat_schedule\n"
            f"print(early, {KEY!r} in get_gdpr_beat_schedule())\n"
        )
        done = subprocess.run(
            [sys.executable, "-W", "error::UserWarning", "-c", script],
            capture_output=True, text=True, timeout=60,
        )
        assert done.returncode == 0, done.stderr
        assert done.stdout.split() == [str(scheduled), "True"]

    def test_without_any_settings(self):
        done = subprocess.run(
            [sys.executable, "-c",
             "import os; os.environ.pop('DJANGO_SETTINGS_MODULE', None)\n"
             "from stapel_gdpr.tasks import get_gdpr_beat_schedule\n"
             f"print({KEY!r} in get_gdpr_beat_schedule())"],
            capture_output=True, text=True, timeout=60,
        )
        assert done.stdout.split() == ["False"], done.stderr


@pytest.mark.django_db
class TestDisabled:
    @pytest.mark.parametrize("value", [False, "maybe"])
    def test_the_task_does_nothing_and_says_so_once(self, clock, settings, caplog, value):
        settings.STAPEL_GDPR = gdpr_conf(
            INACTIVITY_CLOSURE_ENABLED=value,
            INACTIVITY_ACTIVITY_PROVIDER="tests.test_inactivity_closure.last_activity",
        )
        past, due = make_user(400), make_user(351)
        with caplog.at_level(logging.INFO, logger="stapel_gdpr"):
            assert not check_inactive_accounts()
        assert not is_closed(past)
        assert not letters(past) and not letters(due)
        records = [r for r in caplog.records if "inactivity check skipped" in r.getMessage()]
        assert [r.levelno for r in records] == [logging.INFO]


@pytest.mark.django_db
class TestWarnedFirst:
    def test_first_run_warns_an_account_past_the_threshold(self, clock, enabled):
        user = make_user(3000)
        result = check_inactive_accounts()
        assert not is_closed(user)
        assert letters(user) == [{"days_remaining": 14}]
        assert (result["warned_final"], result["closed"]) == (1, 0)

    def test_closed_exactly_after_the_lead(self, clock, enabled):
        user = make_user(3000)
        check_inactive_accounts()
        clock.now += 14 * DAY - timedelta(seconds=1)
        check_inactive_accounts()
        assert not is_closed(user)
        clock.now += timedelta(seconds=1)
        assert check_inactive_accounts()["closed"] == 1
        assert is_closed(user)
        closure = AccountClosureRequest.objects.get(user_id=user.pk)
        assert closure.trigger == AccountClosureRequest.TRIGGER_INACTIVITY
        assert letters(user, "gdpr.inactivity_closed") == [{}]

    def test_the_whole_course(self, clock, enabled):
        user = make_user(304)
        run_for(clock, 60)
        assert letters(user) == [{"days_remaining": 60}, {"days_remaining": 14}]
        assert not is_closed(user)
        run_for(clock, 1)
        assert is_closed(user)
        assert len(letters(user)) == 2

    @pytest.mark.parametrize("idle", [306, 340, 350])
    def test_a_missed_first_letter_is_sent_late(self, clock, enabled, idle):
        user = make_user(idle)
        check_inactive_accounts()
        assert letters(user) == [{"days_remaining": 365 - idle}]

    @pytest.mark.parametrize("idle", [352, 364])
    def test_a_missed_final_letter_postpones_the_closure(self, clock, enabled, idle):
        user = make_user(idle)
        run_for(clock, 13)
        assert letters(user) == [{"days_remaining": 14}]
        assert not is_closed(user)
        run_for(clock, 1)
        assert is_closed(user)

    @pytest.mark.parametrize("failure", ["refused", "raises"])
    def test_a_failed_letter_does_not_start_the_clock(
        self, clock, enabled, monkeypatch, failure,
    ):
        def send(**kwargs):
            if failure == "raises":
                raise RuntimeError("transport down")
            return False

        user = make_user(400)
        with monkeypatch.context() as patch:
            patch.setattr("stapel_core.notifications.request_notification", send)
            run_for(clock, 20)
        assert not is_closed(user)
        run_for(clock, 13)
        assert not is_closed(user)
        run_for(clock, 1)
        assert is_closed(user)

    def test_no_address_no_letter_no_closure(self, clock, enabled):
        user = make_user(400, email=None)
        assert check_inactive_accounts()["no_address"] == 1
        run_for(clock, 20)
        assert not is_closed(user)

    def test_a_guest_is_not_closed(self, clock, enabled):
        from django.contrib.auth import get_user_model

        guest = get_user_model().create_anonymous_user()
        type(guest).objects.filter(pk=guest.pk).update(last_login=clock.now - 400 * DAY)
        run_for(clock, 20)
        assert not is_closed(guest)

    def test_a_sign_in_after_the_letter_makes_it_void(self, clock, enabled):
        user = make_user(400)
        check_inactive_accounts()
        clock.now += 5 * DAY
        type(user).objects.filter(pk=user.pk).update(last_login=clock.now)
        clock.now += 400 * DAY
        run_for(clock, 13)
        assert not is_closed(user)
        assert len(letters(user)) == 2
        run_for(clock, 1)
        assert is_closed(user)

    def test_repeated_runs_repeat_nothing(self, clock, enabled):
        user = make_user(400)
        for _ in range(3):
            check_inactive_accounts()
        assert len(letters(user)) == 1
        clock.now += 14 * DAY
        for _ in range(3):
            check_inactive_accounts()
        assert is_closed(user)
        assert AccountClosureRequest.objects.filter(user_id=user.pk).count() == 1
        assert len(letters(user, "gdpr.inactivity_closed")) == 1


@pytest.mark.django_db
class TestActivity:
    def test_a_session_in_use_keeps_the_account(self, clock, enabled):
        user = make_user(800)
        measured[str(user.pk)] = clock.now - 3 * DAY
        assert check_inactive_accounts()["active"] == 1
        run_for(clock, 100)
        assert not is_closed(user)
        assert not letters(user)

    def test_a_session_used_after_the_letter_keeps_the_account(self, clock, enabled):
        user = make_user(800)
        check_inactive_accounts()
        measured[str(user.pk)] = clock.now + DAY
        run_for(clock, 30)
        assert not is_closed(user)

    @pytest.mark.parametrize("provider", ["", "tests.nowhere.missing", "tests.support.revoked_users"])
    def test_without_a_usable_provider_nobody_is_closed(self, clock, enabled, provider):
        enabled.STAPEL_GDPR = gdpr_conf(
            INACTIVITY_CLOSURE_ENABLED=True, INACTIVITY_ACTIVITY_PROVIDER=provider,
        )
        user = make_user(800)
        assert check_inactive_accounts()["unmeasured"] == 1
        run_for(clock, 20)
        assert not is_closed(user)
        assert not letters(user)

    @pytest.mark.parametrize("answer", [
        None, RuntimeError("down"), "2020-01-01", datetime(2020, 1, 1), 0, False,
    ], ids=repr)
    def test_an_answer_that_measures_nothing_keeps_the_account(self, clock, enabled, answer):
        user = make_user(800)
        check_inactive_accounts()
        measured[str(user.pk)] = answer
        clock.now += 14 * DAY
        assert check_inactive_accounts()["unmeasured"] == 1
        assert not is_closed(user)

    def test_an_account_that_never_signed_in_is_counted_and_kept(self, clock, enabled):
        user = make_user(None)
        measured[str(user.pk)] = clock.now - 3000 * DAY
        assert check_inactive_accounts()["never_signed_in"] == 1
        run_for(clock, 20)
        assert not is_closed(user)
        assert not letters(user)

    def test_a_cancelled_closure_is_not_opened_again(self, clock, enabled):
        user = make_user(400)
        run_for(clock, 14)
        assert is_closed(user)
        gdpr_orchestrator.cancel_closure(user.pk)
        run_for(clock, 300)
        assert not is_closed(user)
        assert len(letters(user)) == 1

    def test_a_sign_in_during_the_run_wins(self, clock, enabled, monkeypatch):
        from stapel_gdpr import inactivity

        user = make_user(400)
        check_inactive_accounts()
        clock.now += 14 * DAY
        close = inactivity._close

        def sign_in_first(user_id, *args):
            type(user).objects.filter(pk=user_id).update(last_login=clock.now)
            return close(user_id, *args)

        monkeypatch.setattr(inactivity, "_close", sign_in_first)
        assert check_inactive_accounts()["active"] == 1
        assert not is_closed(user)


@pytest.mark.django_db
class TestNeverClosed:
    @pytest.mark.parametrize("fields", [
        {"is_staff": True}, {"is_superuser": True}, {"staff_roles": ["support"]},
    ], ids=lambda f: next(iter(f)))
    def test_staff(self, clock, enabled, fields):
        user = make_user(800, **fields)
        assert check_inactive_accounts()["staff"] == 1
        run_for(clock, 20)
        assert not is_closed(user)
        assert not letters(user)

    @pytest.mark.parametrize("answer, outcome", [
        (True, "vetoed"), ("paid until March", "vetoed"), (RuntimeError("down"), "veto_failed"),
    ], ids=["true", "reason", "raises"])
    def test_the_host_can_keep_an_account(self, clock, enabled, caplog, answer, outcome):
        user = make_user(800)
        check_inactive_accounts()
        kept[str(user.pk)] = answer
        clock.now += 14 * DAY
        assert check_inactive_accounts()[outcome] == 1
        assert not is_closed(user)
        logged = any("INACTIVITY_CLOSURE_VETO raised" in r.getMessage() for r in caplog.records)
        assert logged is (outcome == "veto_failed")

    def test_a_vetoed_account_gets_no_letter(self, clock, enabled):
        user = make_user(351)
        kept[str(user.pk)] = True
        check_inactive_accounts()
        assert not letters(user)

    def test_a_veto_that_cannot_be_imported_keeps_everybody(self, clock, enabled):
        user = make_user(800)
        check_inactive_accounts()
        enabled.STAPEL_GDPR = {
            **enabled.STAPEL_GDPR, "INACTIVITY_CLOSURE_VETO": "tests.nowhere.veto",
        }
        clock.now += 14 * DAY
        assert check_inactive_accounts()["veto_failed"] == 1
        assert not is_closed(user)

    def test_legal_hold(self, clock, enabled):
        user = make_user(800)
        LegalHold.objects.create(user_id=user.pk, reason="litigation")
        assert check_inactive_accounts()["held"] == 1
        run_for(clock, 20)
        assert not is_closed(user)
        assert not letters(user)

    def test_an_open_closure_is_left_alone(self, clock, enabled):
        user = make_user(800)
        gdpr_orchestrator.initiate_closure(user.pk)
        run_for(clock, 20)
        assert AccountClosureRequest.objects.filter(user_id=user.pk).count() == 1
        assert not letters(user)

    def test_one_failure_does_not_stop_the_run(self, clock, enabled, monkeypatch, caplog):
        first, second = make_user(800), make_user(800)
        check_inactive_accounts()
        clock.now += 14 * DAY
        initiate = gdpr_orchestrator.initiate_closure

        def flaky(user_id, **kwargs):
            if user_id == first.pk:
                raise RuntimeError(first.email)
            return initiate(user_id, **kwargs)

        monkeypatch.setattr(gdpr_orchestrator, "initiate_closure", flaky)
        result = check_inactive_accounts()
        assert (result["failed"], result["closed"]) == (1, 1)
        assert not is_closed(first) and is_closed(second)
        assert first.email not in caplog.text


@pytest.mark.django_db
def test_random_courses_never_close_without_a_warning_or_over_activity(
    clock, enabled, monkeypatch,
):
    """600 random courses of runs, failed letters, sign-ins, refreshes, vetoes.

    The oracle keeps its own notes and does not read the library's record.
    """
    rng = random.Random(20261224)
    accepted: list = []
    transport = {"up": True}

    def send(**kwargs):
        if kwargs["notification_type"] != "gdpr.inactivity_warning":
            return True
        if not transport["up"]:
            if rng.random() < 0.5:
                raise RuntimeError("down")
            return False
        accepted.append((clock.now, kwargs["variables"]["days_remaining"]))
        return True

    monkeypatch.setattr("stapel_core.notifications.request_notification", send)
    closed = spared = 0
    for _ in range(600):
        clock.now = START
        accepted.clear()
        user = make_user(rng.choice([200, 300, 345, 360, 500, 2000]) + rng.random())
        key, active_at = str(user.pk), user.last_login
        for _ in range(rng.randint(5, 40)):
            clock.now += rng.choice([0.01, 1, 1, 1, 3, 13.5, 14, 30, 120]) * DAY
            action = rng.random()
            if action < 0.05:
                active_at = clock.now
                type(user).objects.filter(pk=user.pk).update(last_login=clock.now)
            elif action < 0.09:
                active_at = clock.now
                measured[key] = clock.now
            transport["up"] = rng.random() < 0.7
            unknown = rng.random() < 0.15
            vetoed = rng.random() < 0.15
            known = measured.get(key)
            if unknown:
                measured[key] = rng.choice([None, RuntimeError("down")])
            kept[key] = rng.choice([True, RuntimeError("down")]) if vetoed else False
            before = len(accepted)
            check_inactive_accounts()
            if rng.random() < 0.2:
                check_inactive_accounts()
            assert len(accepted) - before <= 1
            measured.pop(key, None)
            if known is not None:
                measured[key] = known
            if is_closed(user):
                closed += 1
                assert not unknown and not vetoed
                assert active_at <= clock.now - 365 * DAY
                # A letter that announced 14 days or more, sent 14 days ago or
                # earlier, with no activity since.
                assert any(
                    active_at < at <= clock.now - 14 * DAY and days >= 14
                    for at, days in accepted
                )
                assert AccountClosureRequest.objects.filter(user_id=user.pk).count() == 1
                break
        else:
            spared += 1
        user.delete()
    assert closed > 100 and spared > 100


class TestChecks:
    def _ids(self, settings, **conf):
        settings.STAPEL_GDPR = gdpr_conf(**conf)
        return {p.id: p for p in checks.check_inactivity_closure()}

    def test_silent_when_off(self, settings):
        assert not self._ids(settings, INACTIVITY_CLOSURE_VETO="tests.nowhere.veto")

    def test_enabled_is_reported_with_the_threshold(self, settings):
        found = self._ids(
            settings, INACTIVITY_CLOSURE_ENABLED=True,
            INACTIVITY_ACTIVITY_PROVIDER="tests.test_inactivity_closure.last_activity",
        )
        assert set(found) == {"gdpr.W027"}
        assert "ENABLED" in found["gdpr.W027"].msg and "365 days" in found["gdpr.W027"].msg

    def test_enabled_without_a_provider(self, settings):
        assert set(self._ids(settings, INACTIVITY_CLOSURE_ENABLED=True)) == {
            "gdpr.W027", "gdpr.W028",
        }

    @pytest.mark.parametrize("key", ["INACTIVITY_ACTIVITY_PROVIDER", "INACTIVITY_CLOSURE_VETO"])
    def test_a_path_that_cannot_be_used(self, settings, key):
        found = self._ids(settings, INACTIVITY_CLOSURE_ENABLED=True, **{key: "tests.nowhere.fn"})
        assert key in found["gdpr.E029"].msg

    def test_a_value_that_is_not_a_boolean(self, settings):
        assert set(self._ids(settings, INACTIVITY_CLOSURE_ENABLED="maybe")) == {"gdpr.E029"}

    @pytest.mark.parametrize("schedule, told", [
        ({}, True),
        ({"mine": {"task": "stapel_gdpr.tasks.check_inactive_accounts"}}, False),
    ])
    def test_enabled_but_not_scheduled(self, settings, schedule, told):
        settings.CELERY_BEAT_SCHEDULE = schedule
        found = self._ids(settings, INACTIVITY_CLOSURE_ENABLED=True)
        assert ("does not contain the task" in found["gdpr.W027"].hint) is told

    def test_registered(self):
        from django.core.checks.registry import registry

        assert checks.check_inactivity_closure in registry.registered_checks


#: The query the changelog gives to a host that ran the task before.
UPGRADE_SQL = """\
SELECT CASE status WHEN 'grace' THEN 'in grace'
                   WHEN 'deleting' THEN 'erasure begun'
                   WHEN 'deleted' THEN 'erased' END AS state,
       user_id, initiated_at, grace_ends_at, deleted_at
FROM gdpr_accountclosurerequest
WHERE trigger = 'inactivity' AND status <> 'cancelled'
ORDER BY grace_ends_at;"""


@pytest.mark.django_db
class TestAlreadyClosed:
    """What the Upgrade section tells a host whose accounts were closed before."""

    def test_the_query_lists_them_by_state(self):
        from django.db import connection

        users = {}
        for state in ("grace", "deleting", "deleted", "cancelled"):
            users[state] = make_user(400)
            closure = gdpr_orchestrator.initiate_closure(users[state].pk, trigger="inactivity")
            AccountClosureRequest.objects.filter(pk=closure.pk).update(status=state)
        gdpr_orchestrator.initiate_closure(make_user(400).pk)

        # `trigger` is quoted nowhere in the text: it has to parse as it stands.
        with connection.cursor() as cursor:
            cursor.execute(UPGRADE_SQL)
            rows = {row[0]: uuid.UUID(str(row[1])) for row in cursor.fetchall()}
        assert rows == {
            "in grace": users["grace"].pk,
            "erasure begun": users["deleting"].pk,
            "erased": users["deleted"].pk,
        }

    def test_the_changelog_gives_this_query(self):
        text = (Path(__file__).parent.parent / "CHANGELOG.md").read_text()
        assert re.sub(r"\s+", " ", UPGRADE_SQL) in re.sub(r"\s+", " ", text)

    def test_one_in_grace_comes_back(
        self, clock, settings, captured_cancellation_events,  # noqa: F811
    ):
        """Also after the grace period ended, until the worker takes it."""
        user = make_user(400)
        gdpr_orchestrator.initiate_closure(user.pk, trigger="inactivity")
        assert is_closed(user)
        clock.now += 31 * DAY
        gdpr_orchestrator.cancel_closure(user.pk)
        assert not is_closed(user)
        assert [e.payload["trigger"] for e in captured_cancellation_events] == ["inactivity"]
        process_expired_grace_periods()
        user.refresh_from_db()
        assert user.is_active and user.email
