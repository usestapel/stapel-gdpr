"""A failed archive deletion is retried until the store confirms it.

Before: ``expire_export`` and the download view nulled ``archive_path`` and
marked the request EXPIRED even when the delete failed. The purge skips
EXPIRED rows and the consumed-orphan pass needs a non-empty key, so the
personal-data archive stayed in the store with nothing left that knew its key.
"""
import os
import uuid
from datetime import timedelta

import pytest
from django.core.files.base import ContentFile
from django.utils import timezone

from stapel_gdpr import export_store
from stapel_gdpr.export_store import PrivateFileSystemStorage
from stapel_gdpr.models import DataExportRequest
from stapel_gdpr.tasks import (
    CLEANUP_BACKOFF_CAP,
    _cleanup_backoff,
    purge_expired_exports,
    reconcile_export_store,
)


class FlakyStore(PrivateFileSystemStorage):
    """A private store whose ``exists``/``delete`` can be made to error."""

    fail_exists = False
    fail_delete = False

    def exists(self, name):
        if FlakyStore.fail_exists:
            raise OSError("store unreachable")
        return super().exists(name)

    def delete(self, name):
        if FlakyStore.fail_delete:
            raise OSError("access denied")
        return super().delete(name)


@pytest.fixture
def flaky_store(settings, tmp_path):
    FlakyStore.fail_exists = False
    FlakyStore.fail_delete = False
    settings.STORAGES = {
        **settings.STORAGES,
        export_store.EXPORT_STORAGE_ALIAS: {
            "BACKEND": f"{FlakyStore.__module__}.FlakyStore",
            "OPTIONS": {"location": str(tmp_path / "store")},
        },
    }
    yield FlakyStore
    FlakyStore.fail_exists = False
    FlakyStore.fail_delete = False


@pytest.fixture
def undeletable(monkeypatch):
    """``os.remove`` refuses the paths added to the returned set."""
    blocked = set()
    real_remove = os.remove

    def remove(path, *args, **kwargs):
        if os.fspath(path) in blocked:
            raise PermissionError(13, "Permission denied", os.fspath(path))
        return real_remove(path, *args, **kwargs)

    monkeypatch.setattr(os, "remove", remove)
    return blocked


def _store_archive(correlation_id=None, request_id=1):
    correlation_id = correlation_id or str(uuid.uuid4())
    key = export_store.archive_key(correlation_id, request_id)
    return export_store.export_storage().save(key, ContentFile(b"PK private data"))


def _expired_row(user, archive_path, **extra):
    return DataExportRequest.objects.create(
        user_id=user.pk,
        status=DataExportRequest.STATUS_READY,
        archive_path=archive_path,
        deadline=timezone.now(),
        download_expires_at=timezone.now() - timedelta(seconds=1),
        download_token_hash=uuid.uuid4().hex,
        **extra,
    )


def _assembling_archive(user):
    """A request mid-assembly whose ZIP is already in the store."""
    cid = str(uuid.uuid4())
    req = DataExportRequest.objects.create(
        user_id=user.pk,
        correlation_id=cid,
        status=DataExportRequest.STATUS_ASSEMBLING,
        deadline=timezone.now(),
    )
    return req, _store_archive(cid, req.pk)


def _reconcile_with_commit_between_reads(monkeypatch, mutate):
    """Run reconciliation with *mutate* committed right after its first
    request query that follows the store listing."""
    from django.db import connection

    state = {"armed": False}
    real_list = export_store.list_archive_keys

    def list_then_arm():
        keys = real_list()
        state["armed"] = True
        return keys

    def hook(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if state["armed"] and sql.lstrip().upper().startswith("SELECT") \
                and "gdpr_dataexportrequest" in sql:
            state["armed"] = False
            mutate()
        return result

    monkeypatch.setattr(export_store, "list_archive_keys", list_then_arm)
    with connection.execute_wrapper(hook):
        reconcile_export_store()
    return state


def _make_due(req):
    DataExportRequest.objects.filter(pk=req.pk).update(
        cleanup_next_attempt_at=timezone.now() - timedelta(seconds=1),
    )


@pytest.mark.django_db
class TestFailedDeleteIsRetried:
    def test_transient_failure_keeps_the_key_and_the_next_purge_deletes(
        self, user, tmp_path, undeletable,
    ):
        archive = tmp_path / "sensitive.zip"
        archive.write_bytes(b"private data")
        req = _expired_row(user, str(archive))
        undeletable.add(str(archive))

        assert purge_expired_exports() == 1

        req.refresh_from_db()
        assert archive.exists()
        # Revoked regardless of the delete.
        assert req.status == DataExportRequest.STATUS_EXPIRED
        assert req.download_token_hash is None
        # The key survives, flagged for retry with a backoff.
        assert req.archive_path == str(archive)
        assert req.cleanup_pending is True
        assert req.cleanup_attempts == 1
        assert req.cleanup_next_attempt_at > timezone.now()

        # Inside the backoff window nothing is retried.
        assert purge_expired_exports() == 0
        req.refresh_from_db()
        assert req.cleanup_attempts == 1

        # Still failing once due: the counter climbs, the key stays.
        _make_due(req)
        assert purge_expired_exports() == 0
        req.refresh_from_db()
        assert req.cleanup_attempts == 2
        assert req.archive_path == str(archive)

        # The store recovers: the next due purge removes the file.
        undeletable.clear()
        _make_due(req)
        assert purge_expired_exports() == 1
        req.refresh_from_db()
        assert not archive.exists()
        assert req.archive_path is None
        assert req.cleanup_pending is False

    def test_an_exists_error_is_not_proof_of_absence(self, user, flaky_store):
        key = _store_archive()
        req = _expired_row(user, key)
        flaky_store.fail_exists = True

        purge_expired_exports()

        req.refresh_from_db()
        assert req.archive_path == key
        assert req.cleanup_pending is True

        flaky_store.fail_exists = False
        _make_due(req)
        assert purge_expired_exports() == 1
        req.refresh_from_db()
        assert req.archive_path is None
        assert not export_store.export_storage().exists(key)

    def test_a_confirmed_absence_clears_the_key(self, user, tmp_path):
        req = _expired_row(user, str(tmp_path / "already-gone.zip"))

        assert purge_expired_exports() == 1

        req.refresh_from_db()
        assert req.archive_path is None
        assert req.cleanup_pending is False

    def test_backoff_grows_and_is_capped(self):
        assert _cleanup_backoff(2) == 2 * _cleanup_backoff(1)
        assert _cleanup_backoff(100) == CLEANUP_BACKOFF_CAP


_CID = "12345678-1234-4123-8123-123456789abc"


@pytest.mark.parametrize("key, parsed", [
    (f"exports/{_CID}/export_1.zip", (_CID, 1)),
    (f"exports/{_CID}/export_12.zip", (_CID, 12)),
    (f"exports/{_CID}/export_0.zip", (_CID, 0)),
    (f"exports/{_CID}/export_1_aB3xY9z.zip", (_CID, 1)),
    (export_store.archive_key(_CID, 42), (_CID, 42)),
])
def test_archive_keys_parse(key, parsed):
    assert export_store.parse_archive_key(key) == parsed


@pytest.mark.parametrize("key", [
    f"exports/{_CID}/export_1.zip\n",
    f"exports/{_CID}/export_01.zip",
    f"exports/{_CID}/export_1_.zip",
    f"exports/{_CID.upper()}/export_1.zip",
    f"/abs/exports/{_CID}/export_1.zip",
    f"exports/{_CID}/export_1.zip.bak",
    f"exports/{_CID}/export_.zip",
    "",
    None,
])
def test_non_archive_keys_do_not_parse(key):
    assert export_store.parse_archive_key(key) is None


@pytest.mark.django_db
def test_a_previous_release_insert_without_the_new_columns_succeeds(user):
    """N-1: the old model's INSERT names none of the cleanup columns."""
    from django.db import connection

    table = DataExportRequest._meta.db_table
    with connection.cursor() as cur:
        cur.execute(
            f"INSERT INTO {table} (user_id, status, expected_services, is_partial, "
            "missing_services, created_at, deadline) VALUES (%s, %s, %s, %s, %s, %s, %s)",
            [user.pk.hex, "pending", "[]", False, "[]", timezone.now(), timezone.now()],
        )
    row = DataExportRequest.objects.get()
    assert row.cleanup_pending is False
    assert row.cleanup_attempts == 0


@pytest.mark.django_db
class TestDownloadKeepsAnUndeletedArchive:
    def test_served_archive_that_fails_to_delete_stays_pending(
        self, authed_client, user, flaky_store,
    ):
        key = _store_archive()
        req = DataExportRequest.objects.create(
            user_id=user.pk,
            status=DataExportRequest.STATUS_READY,
            archive_path=key,
            deadline=timezone.now(),
        )
        token = req.generate_download_token()
        flaky_store.fail_delete = True

        resp = authed_client.post(
            "/gdpr/api/v1/user/data-export/download", {"token": token}, format="json",
        )
        assert resp.status_code == 200
        assert b"".join(resp.streaming_content).startswith(b"PK")

        req.refresh_from_db()
        assert req.download_consumed_at is not None
        assert req.archive_path == key
        assert req.cleanup_pending is True

        flaky_store.fail_delete = False
        _make_due(req)
        purge_expired_exports()
        req.refresh_from_db()
        assert req.archive_path is None
        assert not export_store.export_storage().exists(key)


@pytest.mark.django_db
class TestReconciliation:
    def test_an_archive_no_row_names_is_deleted(self, user, flaky_store):
        # The state the old code left: row forgot the key, file remains.
        cid = str(uuid.uuid4())
        req = DataExportRequest.objects.create(
            user_id=user.pk,
            correlation_id=cid,
            status=DataExportRequest.STATUS_EXPIRED,
            deadline=timezone.now(),
        )
        key = _store_archive(cid, req.pk)

        assert reconcile_export_store() == 1
        assert not export_store.export_storage().exists(key)

    def test_live_and_in_progress_archives_are_kept(self, user, flaky_store):
        live_key = _store_archive()
        DataExportRequest.objects.create(
            user_id=user.pk,
            status=DataExportRequest.STATUS_READY,
            archive_path=live_key,
            deadline=timezone.now(),
            download_expires_at=timezone.now() + timedelta(hours=1),
        )
        cid = str(uuid.uuid4())
        building = DataExportRequest.objects.create(
            user_id=user.pk,
            correlation_id=cid,
            status=DataExportRequest.STATUS_ASSEMBLING,
            deadline=timezone.now(),
        )
        building_key = _store_archive(cid, building.pk)

        assert reconcile_export_store() == 0
        storage = export_store.export_storage()
        assert storage.exists(live_key)
        assert storage.exists(building_key)

    def test_a_retired_row_still_naming_a_key_is_flagged(self, user, flaky_store):
        key = _store_archive()
        req = DataExportRequest.objects.create(
            user_id=user.pk,
            status=DataExportRequest.STATUS_EXPIRED,
            archive_path=key,
            deadline=timezone.now(),
        )

        assert reconcile_export_store() == 1
        req.refresh_from_db()
        assert req.cleanup_pending is True
        assert export_store.export_storage().exists(key)

        purge_expired_exports()
        req.refresh_from_db()
        assert req.archive_path is None
        assert not export_store.export_storage().exists(key)

    def test_an_assembly_committing_mid_reconcile_keeps_its_archive(
        self, user, flaky_store, monkeypatch,
    ):
        """The worker saves the ZIP first and commits READY + key later. That
        commit lands right after reconciliation's first request query."""
        req, key = _assembling_archive(user)

        state = _reconcile_with_commit_between_reads(
            monkeypatch,
            lambda: DataExportRequest.objects.filter(pk=req.pk).update(
                status=DataExportRequest.STATUS_READY, archive_path=key,
            ),
        )

        assert state["armed"] is False  # the interleaving really happened
        req.refresh_from_db()
        assert req.status == DataExportRequest.STATUS_READY
        assert export_store.export_storage().exists(key)

    def test_ready_then_downloading_between_the_reads_keeps_the_archive(
        self, user, flaky_store, monkeypatch,
    ):
        """Between the reads READY commits and a download starts (consumed,
        key still set while the view spools). The request is retired by the
        second read, so only reading the retired set first is safe."""
        req, key = _assembling_archive(user)

        state = _reconcile_with_commit_between_reads(
            monkeypatch,
            lambda: DataExportRequest.objects.filter(pk=req.pk).update(
                status=DataExportRequest.STATUS_READY, archive_path=key,
                download_consumed_at=timezone.now(),
            ),
        )

        assert state["armed"] is False
        assert export_store.export_storage().exists(key)

    def test_foreign_and_malformed_keys_survive(self, user, flaky_store):
        storage = export_store.export_storage()
        cid = str(uuid.uuid4())
        req = DataExportRequest.objects.create(
            user_id=user.pk,
            correlation_id=cid,
            status=DataExportRequest.STATUS_EXPIRED,
            deadline=timezone.now(),
        )
        survivors = [
            storage.save("exports/notes.txt", ContentFile(b"foreign")),
            storage.save(f"exports/{cid}/report.pdf", ContentFile(b"foreign")),
            storage.save(f"exports/{cid}/export_{req.pk}.zip.bak", ContentFile(b"x")),
            storage.save(f"exports/not-a-uuid/export_{req.pk}.zip", ContentFile(b"x")),
            storage.save(f"exports/{cid}/nested/export_{req.pk}.zip", ContentFile(b"x")),
            # Archive-shaped, but the id is not the retired request's.
            storage.save(f"exports/{cid}/export_{req.pk + 1000}.zip", ContentFile(b"x")),
            # Archive-shaped, but no request row at all.
            _store_archive(),
        ]

        assert reconcile_export_store() == 0
        for key in survivors:
            assert storage.exists(key), key

    def test_a_collision_suffixed_archive_of_a_retired_request_is_deleted(
        self, user, flaky_store,
    ):
        cid = str(uuid.uuid4())
        req = DataExportRequest.objects.create(
            user_id=user.pk,
            correlation_id=cid,
            status=DataExportRequest.STATUS_EXPIRED,
            deadline=timezone.now(),
        )
        first = _store_archive(cid, req.pk)
        second = _store_archive(cid, req.pk)
        assert second != first  # the store appended a suffix

        assert reconcile_export_store() == 2
        storage = export_store.export_storage()
        assert not storage.exists(first)
        assert not storage.exists(second)

    def test_an_unlistable_store_deletes_nothing(self, user, flaky_store, monkeypatch):
        def refuse(*args, **kwargs):
            raise OSError("listing denied")

        monkeypatch.setattr(FlakyStore, "listdir", refuse)
        _store_archive()

        assert reconcile_export_store() == 0

    def test_reconciliation_is_wired_into_the_beat_schedule(self):
        from stapel_gdpr.tasks import get_gdpr_beat_schedule

        entry = get_gdpr_beat_schedule()["gdpr-export-store-reconcile"]
        assert entry["task"] == "stapel_gdpr.tasks.reconcile_export_store"
