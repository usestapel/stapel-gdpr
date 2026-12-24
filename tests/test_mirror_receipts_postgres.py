"""Receipts of several mirrors racing on a real PostgreSQL."""
import os
import time

import pytest
from django.db import transaction

from stapel_gdpr.models import ErasurePart, ErasureRequest, MirrorReceipt
from stapel_gdpr.orchestrator import gdpr_orchestrator
from tests.support import gdpr_conf
from tests.test_erasure_retry_postgres import _run_together

pytestmark = [
    pytest.mark.skipif(
        not os.environ.get("STAPEL_TEST_DATABASE_URL"),
        reason="needs a real PostgreSQL: set STAPEL_TEST_DATABASE_URL",
    ),
    pytest.mark.django_db(transaction=True),
]


@pytest.fixture
def erasure(settings, monkeypatch):
    settings.STAPEL_GDPR = gdpr_conf(
        DATA_OWNERS=["identity_mirror"], DATA_OWNERS_VERSION="pg-1",
        IDENTITY_MIRRORS=["chat", "profiles"],
    )
    return gdpr_orchestrator.request_erasure("account", "u-1")


def _deliver(erasure, service):
    def deliver():
        with transaction.atomic():
            gdpr_orchestrator.mark_section_erased(
                erasure.correlation_id, "identity_mirror", service, sender=service,
            )
            time.sleep(0.3)
    return deliver


def test_two_services_answering_together_close_the_part_once(erasure, monkeypatch):
    closed, save = [], ErasurePart.save

    def counting(self, *args, **kwargs):
        if self.state == ErasurePart.STATE_DONE:
            closed.append(self.pk)
        return save(self, *args, **kwargs)

    monkeypatch.setattr(ErasurePart, "save", counting)
    _run_together(_deliver(erasure, "chat"), _deliver(erasure, "profiles"))
    erasure.refresh_from_db()
    assert erasure.state == ErasureRequest.STATE_DELETED
    assert len(closed) == 1
    assert MirrorReceipt.objects.count() == 2


def test_one_receipt_delivered_twice_at_once_is_one(erasure):
    _run_together(_deliver(erasure, "chat"), _deliver(erasure, "chat"))
    erasure.refresh_from_db()
    assert erasure.state == ErasureRequest.STATE_ERASING
    assert MirrorReceipt.objects.count() == 1
