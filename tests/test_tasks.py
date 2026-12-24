"""Celery beat sweep tests — deadlines, retention, grace execution."""
from datetime import timedelta

import pytest
from django.utils import timezone

from stapel_gdpr.models import (
    AccountClosureRequest,
    DataExportRequest,
)
from stapel_gdpr.orchestrator import gdpr_orchestrator
from stapel_gdpr.tasks import (
    get_gdpr_beat_schedule,
    process_expired_grace_periods,
    run_data_export,
    sweep_pending_exports,
)


@pytest.mark.django_db
class TestExportTasks:
    def test_run_data_export_retries_on_failure(self, monkeypatch):
        def boom(request_id):
            raise RuntimeError("db gone")

        monkeypatch.setattr(gdpr_orchestrator, "run_export", boom)
        with pytest.raises(Exception):  # Retry in worker mode, exc when eager
            run_data_export.delay(12345)

    def test_sweep_pending_exports_assembles_expired(self, settings, user):
        settings.GDPR_COLLECTING_SERVICES = ["auth"]
        req = gdpr_orchestrator.request_export(user.pk)
        DataExportRequest.objects.filter(pk=req.pk).update(
            status=DataExportRequest.STATUS_PROCESSING,
            deadline=timezone.now() - timedelta(minutes=1),
        )

        sweep_pending_exports()

        req.refresh_from_db()
        assert req.status == DataExportRequest.STATUS_READY
        assert req.download_token_hash


@pytest.mark.django_db
class TestGraceWorker:
    def test_deletion_error_is_logged_not_raised(self, user, monkeypatch, caplog):
        closure = gdpr_orchestrator.initiate_closure(user.pk)
        AccountClosureRequest.objects.filter(pk=closure.pk).update(
            grace_ends_at=timezone.now() - timedelta(hours=1),
        )

        def boom(c):
            raise RuntimeError("provider exploded")

        monkeypatch.setattr(gdpr_orchestrator, "execute_deletion", boom)
        process_expired_grace_periods()  # must not raise

        closure.refresh_from_db()
        assert closure.status == AccountClosureRequest.STATUS_GRACE
        assert any("execute_deletion failed" in r.message for r in caplog.records)


class TestMiscTasks:
    def test_beat_schedule_contains_all_sweeps(self):
        schedule = get_gdpr_beat_schedule()
        assert set(schedule) == {
            "gdpr-export-deadline-sweep",
            "gdpr-account-closure-worker",
            "gdpr-retention-cleanup",
            # Retention of the archives themselves and the owner-silence
            # sweep are scheduled work too: unwired, they are the defect.
            "gdpr-export-archive-purge",
            "gdpr-deletion-deadline-sweep",
            # Owner liveness and the DSAR clocks are scheduled work too: an
            # owner nobody probes is silent, and an unswept DSAR deadline is
            # a statutory one nobody is told about.
            "gdpr-data-owner-probe",
            "gdpr-dsar-deadline-sweep",
            "gdpr-export-store-reconcile",
        }
        for entry in schedule.values():
            assert entry["task"].startswith("stapel_gdpr.tasks.")
            assert "schedule" in entry


class DummyRegProvider:
    """Referenced by dotted path in test_app_ready_registers_providers."""

    section = "dummyreg"

    def export(self, user_id):
        return {}

    def delete(self, user_id):
        pass

    def anonymize(self, user_id):
        pass


def test_app_ready_registers_providers(settings):
    from django.apps import apps as django_apps

    from stapel_core.gdpr import gdpr_registry

    settings.GDPR_PROVIDERS = ["tests.test_tasks.DummyRegProvider"]
    cfg = django_apps.get_app_config("gdpr")
    try:
        cfg._register_gdpr_providers()
        assert "dummyreg" in gdpr_registry.sections
    finally:
        gdpr_registry._providers = [
            p for p in gdpr_registry._providers if p.section != "dummyreg"
        ]
