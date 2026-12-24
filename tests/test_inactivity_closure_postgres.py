"""Overlapping inactivity runs, and a sign-in racing one, on a real PostgreSQL."""
import os
import threading
import time
from datetime import timedelta

import pytest
from django.db import connections, transaction
from django.utils import timezone

from stapel_gdpr.models import AccountClosureRequest, InactivityWarning
from stapel_gdpr.tasks import check_inactive_accounts
from tests.test_erasure_retry_postgres import _run_together
from tests.test_inactivity_closure import (  # noqa: F401 - fixtures
    _fresh,
    enabled,
    is_closed,
    letters,
    make_user,
)

pytestmark = [
    pytest.mark.skipif(
        not os.environ.get("STAPEL_TEST_DATABASE_URL"),
        reason="needs a real PostgreSQL: set STAPEL_TEST_DATABASE_URL",
    ),
    pytest.mark.django_db(transaction=True),
]


def _warned(user):
    InactivityWarning.objects.create(
        user_id=user.pk, final_sent_at=timezone.now() - timedelta(days=15),
    )


@pytest.mark.parametrize("first_letter", [True, False], ids=["row", "no-row"])
def test_two_runs_send_one_letter(enabled, monkeypatch, first_letter):  # noqa: F811
    from stapel_core import notifications

    send = notifications.request_notification

    def slowly(**kwargs):
        time.sleep(0.3)
        return send(**kwargs)

    monkeypatch.setattr("stapel_core.notifications.request_notification", slowly)
    user = make_user(800)
    if first_letter:
        InactivityWarning.objects.create(
            user_id=user.pk, first_sent_at=timezone.now() - timedelta(days=400),
        )
    _run_together(check_inactive_accounts, check_inactive_accounts)
    assert len(letters(user)) == 1


def test_two_runs_close_once(enabled):  # noqa: F811
    users = [make_user(800) for _ in range(10)]
    for user in users:
        _warned(user)
    _run_together(check_inactive_accounts, check_inactive_accounts)
    for user in users:
        assert is_closed(user)
        assert AccountClosureRequest.objects.filter(user_id=user.pk).count() == 1
        assert len(letters(user, "gdpr.inactivity_closed")) == 1


def test_a_sign_in_not_committed_yet_keeps_the_account(enabled):  # noqa: F811
    """The run waits for the row and reads the sign-in that was in progress."""
    user = make_user(800)
    _warned(user)
    signed_in, finish = threading.Event(), threading.Event()

    def sign_in():
        try:
            with transaction.atomic():
                type(user).objects.filter(pk=user.pk).update(last_login=timezone.now())
                signed_in.set()
                finish.wait(timeout=20)
        finally:
            connections.close_all()

    login = threading.Thread(target=sign_in)
    login.start()
    assert signed_in.wait(timeout=20)
    threading.Timer(0.5, finish.set).start()
    result = check_inactive_accounts()
    login.join(timeout=20)
    assert result["active"] == 1
    assert not is_closed(user)
