# ruff: noqa: F811 - fixtures are imported by name
"""Stuck means "call a human": one event and one report per transition."""
import json
from datetime import timedelta
from pathlib import Path

import pytest
from django.utils import timezone

import stapel_gdpr
from stapel_core.comm import subscribe_action
from stapel_core.observability.errors import ErrorReporter, set_error_reporter

from stapel_gdpr.models import AccountClosureRequest, ErasurePart
from stapel_gdpr.orchestrator import gdpr_orchestrator
from stapel_gdpr.tasks import process_expired_grace_periods, sweep_deletion_deadlines
from tests.support import gdpr_conf
from tests.test_erasure_retry import (  # noqa: F401 - fixtures
    _due_closure,
    _reset,
    _run_worker,
    providers,
)

STUCK: list[dict] = []
RAISING: list[Exception] = []


def _on_stuck(event):
    if RAISING:
        raise RAISING.pop(0)
    STUCK.append(event.payload)


subscribe_action("gdpr.erasure.stuck", _on_stuck)


@pytest.fixture(autouse=True)
def _clear():
    STUCK.clear()
    RAISING.clear()


@pytest.fixture
def reports():
    class Recorder(ErrorReporter):
        def __init__(self):
            self.seen = []

        def capture_message(self, message, *, context=None, tags=None, level="error"):
            self.seen.append((message, level, dict(tags), dict(context)))

    recorder = Recorder()
    set_error_reporter(recorder)
    yield recorder.seen
    set_error_reporter(None)


@pytest.fixture
def run(django_capture_on_commit_callbacks):
    def _run(closure):
        with django_capture_on_commit_callbacks(execute=True):
            return _run_worker(closure)
    return _run


def _set(settings, **conf):
    settings.STAPEL_GDPR = {**settings.STAPEL_GDPR, **conf}


def _silent_to_the_cap(settings, user, run):
    settings.STAPEL_GDPR = gdpr_conf(
        DATA_OWNERS=["remote"], DATA_OWNERS_VERSION="stuck-1", ERASURE_MAX_ATTEMPTS=1,
    )
    closure = run(_due_closure(user))
    for _ in range(2):
        ErasurePart.objects.update(deadline=timezone.now() - timedelta(minutes=1))
        sweep_deletion_deadlines()
        run(closure)
    return closure


@pytest.mark.django_db
class TestOneSignalPerTransition:
    def _assert_one(self, closure, reports, user, code):
        assert closure.is_erasure_stuck
        (payload,) = STUCK
        assert payload == {
            "closure_id": closure.pk, "correlation_id": closure.correlation_id,
            "attempts": closure.erasure_attempts, "last_error": code,
            "stuck_at": closure.erasure_stuck_at.isoformat(),
        }
        assert str(user.pk) not in json.dumps(payload)
        ((message, level, tags, context),) = reports
        assert (message, level) == ("GDPR erasure stuck", "error")
        assert context == payload
        assert str(user.pk) not in json.dumps(tags, default=str)

    def test_a_failure_at_the_cap(self, settings, user, providers, reports, run):
        _set(settings, ERASURE_MAX_ATTEMPTS=1)
        providers[1].failures = 9
        closure = run(_due_closure(user))
        self._assert_one(closure, reports, user, "flaky:RuntimeError")
        for _ in range(3):
            run(closure)
        self._assert_one(closure, reports, user, "flaky:RuntimeError")

        gdpr_orchestrator.redrive_closure(closure.pk)
        assert [p["last_error"] for p in STUCK] == ["flaky:RuntimeError"] * 2

    def test_owners_silent_at_the_cap(self, settings, user, reports, run):
        closure = _silent_to_the_cap(settings, user, run)
        self._assert_one(closure, reports, user, "remote:Timeout")
        run(closure)
        assert len(STUCK) == len(reports) == 1

    def test_the_payload_matches_its_schema(self, settings, user, providers, run):
        jsonschema = pytest.importorskip("jsonschema")
        _set(settings, ERASURE_MAX_ATTEMPTS=1)
        providers[1].failures = 1
        run(_due_closure(user))
        path = Path(stapel_gdpr.__file__).parent / "schemas/emits/gdpr.erasure.stuck.json"
        jsonschema.validate(STUCK[0], json.loads(path.read_text()))


@pytest.mark.django_db
class TestARaisingSubscriber:
    """Without an outbox the subscriber runs inside the transition."""

    def test_the_next_run_repeats_a_failure_at_the_cap(
        self, settings, user, providers, reports, run,
    ):
        _set(settings, ERASURE_MAX_ATTEMPTS=1)
        providers[1].failures = 9
        RAISING.append(RuntimeError("pager is down"))
        closure = run(_due_closure(user))
        assert not closure.is_erasure_stuck
        assert (closure.erasure_attempts, closure.erasure_claim) == (1, "")
        assert closure.erasure_last_error == "flaky:RuntimeError"
        assert STUCK == reports == []

        process_expired_grace_periods()  # due at once, no waiting for a claim to expire
        closure.refresh_from_db()
        assert closure.is_erasure_stuck
        assert STUCK[0]["last_error"] == "flaky:RuntimeError"
        assert len(STUCK) == 1
        assert providers[1].failures == 8  # the provider was not run for it

    def test_the_next_run_repeats_a_silent_owner_at_the_cap(self, settings, user, reports, run):
        RAISING.append(RuntimeError("pager is down"))
        closure = _silent_to_the_cap(settings, user, run)
        assert not closure.is_erasure_stuck
        assert STUCK == reports == []
        run(closure)
        assert closure.is_erasure_stuck
        assert len(STUCK) == len(reports) == 1


@pytest.mark.django_db
def test_a_concurrent_transition_signals_once(settings, user, providers):
    closure = _due_closure(user)
    AccountClosureRequest.objects.filter(pk=closure.pk).update(
        status="deleting", correlation_id="11111111-2222-4333-8444-555555555555",
        erasure_attempts=10, erasure_last_error="flaky:RuntimeError",
        erasure_next_attempt_at=timezone.now() - timedelta(minutes=1),
    )
    first, second = (AccountClosureRequest.objects.get(pk=closure.pk) for _ in range(2))
    gdpr_orchestrator.execute_deletion(first)
    gdpr_orchestrator.execute_deletion(second)
    assert len(STUCK) == 1
