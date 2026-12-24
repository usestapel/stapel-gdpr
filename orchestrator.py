"""
GDPROrchestrator — coordinates export and deletion across all registered providers.

Monolith mode:   providers run in-process via gdpr_registry; staging_dir used for files.
Microservices:   orchestrator publishes bus events; each service handles its own data,
                 uploads to object storage, and publishes a completion event.
                 The orchestrator assembles the final archive by downloading from storage.
"""
import logging
import shutil
import time
import uuid as uuid_lib
import zipfile
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import NamedTuple, Union

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from stapel_core.gdpr import (
    GDPR_DELETE_REQUESTED,
    GDPR_EXPORT_REQUESTED,
    gdpr_registry,
)

from . import export_store, lifecycle, metrics, mirrors
from .conf import gdpr_settings, parse_switch
from .models import (
    AccountClosureRequest,
    DataExportPart,
    DataExportRequest,
    ErasurePart,
    ErasureRequest,
    LegalHold,
    MirrorHold,
    MirrorReceipt,
)
from .owners import SUBJECT_ACCOUNT, data_owner_report, subject_types

logger = logging.getLogger(__name__)

# Framework users have UUID primary keys; str is accepted for convenience.
UserId = Union[uuid_lib.UUID, str]


@dataclass
class RedrivePlan:
    """What re-driving one timed-out erasure does (see ``redrive_timed_out``).

    Attributes:
        request_id: The ErasureRequest re-driven.
        unanswered: Owners whose part is reset and asked again.
        failed: Owners that answered "could not erase"; left as they are.
        undeclared: Unanswered owners the current registry no longer declares
            — asking again will not reach them.
        local_retry: The closure's own local erasure is re-entered.
        blocked: Why nothing may be asked again: ``legal_hold``,
            ``closure_cancelled``, or the stuck code of the closure. Empty when
            the re-drive may proceed.
    """
    request_id: int
    unanswered: list = field(default_factory=list)
    failed: list = field(default_factory=list)
    undeclared: list = field(default_factory=list)
    local_retry: bool = False
    blocked: str = ''


#: Spacing of failed erasure attempts: base * 2**(attempts-1), capped.
ERASURE_BACKOFF_BASE = timedelta(minutes=15)
ERASURE_BACKOFF_CAP = timedelta(hours=24)
#: How long one run owns a closure without renewing its claim. Renewed before
#: every provider call, so it bounds a single provider, not the whole run.
ERASURE_CLAIM_TTL = timedelta(hours=1)

#: Prefix ``ErasurePart.record_receipt`` gives the receipt of an in-process
#: provider that ran to the end — as opposed to one confirmed over comm.
LOCAL_RECEIPT_PREFIX = 'local:'


def _erasure_backoff(attempts: int) -> timedelta:
    exponent = min(max(attempts - 1, 0), 16)
    return min(ERASURE_BACKOFF_BASE * (2 ** exponent), ERASURE_BACKOFF_CAP)


def _max_erasure_attempts() -> int:
    return max(int(gdpr_settings.ERASURE_MAX_ATTEMPTS or 0), 1)


#: 0.9.6 leaves no trace of a run in progress. A DELETING row it may be working
#: on is left alone until its erasure request is this old.
UNCLAIMED_RUN_GUARD = timedelta(hours=1)

#: ``erasure_last_error`` codes that stop a closure without using up attempts.
#: Prefixed with the owner's name: its provider appeared after the user row was
#: anonymized, so it can no longer find its rows by e-mail or phone.
CODE_LATE_OWNER = 'RegisteredAfterIdentityErased'
#: The account is active again although its closure is being erased.
CODE_USER_ACTIVE = 'UserActiveDuringErasure'
#: ``deleting`` with ``cancelled_at`` set. Only a cancellation sets that field,
#: so a 0.9.6 worker wrote its stale status over a cancelled closure.
CODE_CANCELLED = 'CancelledDuringErasure'

#: At most one "processing is disabled" line per process in this many seconds.
DISABLED_LOG_INTERVAL = 600.0
_disabled_logged_at: float | None = None


_unrecognised_logged: set[str] = set()


def closure_processing_switch() -> bool | None:
    """``ACCOUNT_CLOSURE_PROCESSING_ENABLED`` as written; None = not understood."""
    return parse_switch(gdpr_settings.ACCOUNT_CLOSURE_PROCESSING_ENABLED)


def closure_processing_enabled() -> bool:
    """May this process erase accounts now?

    A value that is not understood, blank included, means no: an erasure
    cannot be undone. It is logged once per process and is ``gdpr.E019``.
    """
    switch = closure_processing_switch()
    if switch is None:
        value = repr(gdpr_settings.ACCOUNT_CLOSURE_PROCESSING_ENABLED)
        if value not in _unrecognised_logged:
            _unrecognised_logged.add(value)
            logger.error(
                'STAPEL_GDPR["ACCOUNT_CLOSURE_PROCESSING_ENABLED"]=%s is not a boolean: '
                'treated as off, no account is being erased', value,
            )
    return switch is True


def log_processing_disabled() -> None:
    """Say that a run was skipped because of the switch, without flooding."""
    global _disabled_logged_at
    now = time.monotonic()
    if _disabled_logged_at is not None and now - _disabled_logged_at < DISABLED_LOG_INTERVAL:
        return
    _disabled_logged_at = now
    logger.warning(
        'GDPR erasure run skipped: STAPEL_GDPR["ACCOUNT_CLOSURE_PROCESSING_ENABLED"] is off, '
        'no account is being erased',
    )


def maybe_running_in_previous_release() -> Q:
    """DELETING rows a 0.9.6 worker may be erasing right now.

    No claim and no next attempt is a shape this release never writes, so the
    row comes from 0.9.6; a young request means its run may not be over.
    """
    return Q(
        Exists(ErasureRequest.objects.filter(
            closure=OuterRef('pk'), requested_at__gt=timezone.now() - UNCLAIMED_RUN_GUARD,
        )),
        status=AccountClosureRequest.STATUS_DELETING,
        erasure_claim='', erasure_next_attempt_at__isnull=True, erasure_stuck_at__isnull=True,
    )


class _Claim(NamedTuple):
    """One run's hold on a closure. A changed correlation id ends it too:
    0.9.6 rewrites that column without looking at the claim."""
    token: str
    correlation_id: str


class _ClaimLost(Exception):
    """Another run took this closure over; the current one must stop."""


#: Shape a remote-supplied ``bucket_path`` must have before this service will
#: open it (security audit 2026-08-11).
#:
#: The value arrives from a peer service — over HTTP (ExportPartReadyView) or
#: over the bus (consume_gdpr_completions) — and its contents are copied
#: verbatim into an archive a USER downloads. Nothing validated it, so a
#: compromised or merely buggy peer could name any key in the bucket and have
#: this service hand it to whoever requested the export. Django's
#: FileSystemStorage refuses traversal; an S3 backend has no such notion —
#: keys are opaque strings and "../" is just characters.
#:
#: Two rules, both applied at ingest (mark_part_ready) AND at open
#: (_download_bucket_parts), because rows written before this rule or by a
#: writer that bypassed the orchestrator must not be readable either.
BUCKET_PATH_PREFIX_TEMPLATE = "gdpr/{correlation_id}/"

#: Segments that are never a legitimate part of an export key: traversal,
#: absolutes, Windows separators/drives, and anything URL-shaped.
_BUCKET_PATH_REJECTED = ("..", "\\", "://", "\x00")


def export_bucket_prefix(correlation_id: str) -> str:
    """The prefix a part's ``bucket_path`` must start with, or "" if opted out.

    ``STAPEL_GDPR["EXPORT_BUCKET_PREFIX"]`` is a template over the request's
    own correlation id, so a peer can only ever name a key belonging to the
    export it was asked about — the property that stops one user's archive
    from absorbing another's. Set it to "" to accept any key (see MODULE.md;
    reported by ``manage.py check`` as gdpr.W007).
    """
    template = gdpr_settings.EXPORT_BUCKET_PREFIX
    if not template:
        return ""
    return str(template).format(correlation_id=correlation_id)


def is_safe_bucket_path(bucket_path: str, correlation_id: str) -> bool:
    """Whether *bucket_path* may be opened for the export *correlation_id*."""
    if not bucket_path or not isinstance(bucket_path, str):
        return False
    if bucket_path.startswith("/") or bucket_path.startswith("~"):
        return False
    if any(token in bucket_path for token in _BUCKET_PATH_REJECTED):
        return False
    if any(ch in bucket_path for ch in ("\r", "\n")):
        return False
    prefix = export_bucket_prefix(correlation_id)
    # The shape rules above hold even when a host opted out of the prefix:
    # traversal and absolute keys are never a legitimate export part.
    return not prefix or bucket_path.startswith(prefix)


#: mkdir -p with owner-only permissions (0700). Lives in
#: :mod:`stapel_gdpr.export_store` now, next to the roots it creates.
_secure_mkdir = export_store.secure_mkdir


def _collecting_services() -> list[str]:
    """Services expected to contribute to an export.

    Every declared data owner, plus whatever a host listed the old way
    (GDPR_COLLECTING_SERVICES) and whatever is registered in-process — the
    union, because an owner that is not asked cannot be reported missing.
    """
    expected = list(data_owner_report().names)
    for name in list(getattr(settings, 'GDPR_COLLECTING_SERVICES', []) or []) + gdpr_registry.sections:
        if name not in expected:
            expected.append(name)
    return expected


class GDPROrchestrator:

    # -------------------------------------------------------------------------
    # Export
    # -------------------------------------------------------------------------

    def request_export(self, user_id: UserId) -> DataExportRequest:
        """Create a new export request and dispatch it to all services via the bus.

        Raises ValueError('export_cooldown') if a recent request already exists.
        """
        import uuid
        from datetime import timedelta

        recent_cutoff = timezone.now() - timedelta(days=30)
        if DataExportRequest.objects.filter(
            user_id=user_id,
            created_at__gte=recent_cutoff,
            status__in=[
                DataExportRequest.STATUS_PENDING,
                DataExportRequest.STATUS_PROCESSING,
                DataExportRequest.STATUS_READY,
            ],
        ).exists():
            raise ValueError('export_cooldown')

        expected = _collecting_services()
        correlation_id = str(uuid.uuid4())

        req = DataExportRequest.objects.create(
            user_id=user_id,
            expected_services=expected,
            correlation_id=correlation_id,
            deadline=timezone.now() + timedelta(hours=24),
        )
        for section in expected:
            DataExportPart.objects.create(request=req, service=section)

        self._publish_export_requested(req)
        return req

    def _publish_export_requested(self, req: DataExportRequest) -> None:
        try:
            from stapel_core.bus.event import Event
            from stapel_core.bus.router import get_bus
            get_bus().publish(GDPR_EXPORT_REQUESTED, Event(
                event_type=GDPR_EXPORT_REQUESTED,
                service='gdpr',
                payload={
                    'correlation_id': req.correlation_id,
                    'user_id': str(req.user_id),
                    'request_id': req.pk,
                },
                key=str(req.user_id),
            ))
            logger.info('GDPR export requested [correlation=%s user=%s services=%s]',
                        req.correlation_id, req.user_id, req.expected_services)
        except Exception as e:
            logger.error('Failed to publish GDPR export event: %s', e)
            raise

    def run_export(self, request_id: int) -> None:
        """Execute export for all local (in-process) providers. Used in monolith mode."""
        # select_for_update() requires an open transaction — without one
        # Django raises TransactionManagementError on every call.
        with transaction.atomic():
            req = DataExportRequest.objects.select_for_update().get(pk=request_id)
            if req.status not in (DataExportRequest.STATUS_PENDING, DataExportRequest.STATUS_PROCESSING):
                return

            req.status = DataExportRequest.STATUS_PROCESSING
            req.save(update_fields=['status'])

        staging_dir = _secure_mkdir(self._staging_dir(request_id))

        for provider in gdpr_registry.providers:
            part = req.parts.filter(service=provider.section).first()
            if not part or part.status == DataExportPart.STATUS_DONE:
                continue
            try:
                provider_dir = staging_dir / provider.section
                provider_dir.mkdir(exist_ok=True)
                provider.export_to_staging(req.user_id, provider_dir)
                part.status       = DataExportPart.STATUS_DONE
                part.completed_at = timezone.now()
            except Exception as e:
                logger.error('GDPR export failed [%s / %s]: %s', request_id, provider.section, e)
                part.status = DataExportPart.STATUS_FAILED
                part.error  = str(e)
            part.save(update_fields=['status', 'completed_at', 'error'])

        self._try_assemble(req, staging_dir)

    def mark_part_ready(self, correlation_id: str, service: str, bucket_path: str) -> None:
        """Called when a remote service publishes gdpr.export.completed."""
        try:
            req = DataExportRequest.objects.get(correlation_id=correlation_id)
        except DataExportRequest.DoesNotExist:
            logger.warning('GDPR export completed for unknown correlation_id=%s service=%s',
                           correlation_id, service)
            return

        if bucket_path and not is_safe_bucket_path(bucket_path, req.correlation_id):
            # Refuse the part rather than store a key we will not open later:
            # the export then reports this service as missing (an honestly
            # partial archive) instead of carrying somebody else's object.
            logger.error(
                'GDPR part refused: bucket_path outside %r [correlation=%s service=%s path=%s]',
                export_bucket_prefix(req.correlation_id) or '<shape rules only>',
                correlation_id, service, bucket_path,
            )
            return

        updated = DataExportPart.objects.filter(
            request=req, service=service,
        ).exclude(status=DataExportPart.STATUS_DONE).update(
            status=DataExportPart.STATUS_DONE,
            bucket_path=bucket_path,
            completed_at=timezone.now(),
        )
        if not updated:
            logger.debug('GDPR part already done or unknown [correlation=%s service=%s]',
                         correlation_id, service)
            return

        req.refresh_from_db()
        self._try_assemble(req, self._staging_dir(req.pk))

    def sweep_deadlines(self) -> None:
        """Force-assemble partial archives for requests past their 24h deadline."""
        expired = DataExportRequest.objects.filter(
            status=DataExportRequest.STATUS_PROCESSING,
            deadline__lte=timezone.now(),
        )
        for req in expired:
            logger.warning('GDPR export deadline reached, assembling partial [request=%s]', req.pk)
            self._try_assemble(req, self._staging_dir(req.pk), force=True)

    def _try_assemble(self, req: DataExportRequest, staging_dir: Path, force: bool = False) -> None:
        """Assemble the archive exactly once.

        Guarded with SELECT ... FOR UPDATE and an ASSEMBLING status flip so
        concurrent part completions (bus consumer + HTTP callback + sweep)
        cannot build the zip twice.
        """
        with transaction.atomic():
            locked = DataExportRequest.objects.select_for_update().get(pk=req.pk)
            if locked.status not in (
                DataExportRequest.STATUS_PENDING,
                DataExportRequest.STATUS_PROCESSING,
            ):
                return  # already assembling / ready / failed / expired
            if not (locked.all_parts_done or force or timezone.now() >= locked.deadline):
                return
            locked.status = DataExportRequest.STATUS_ASSEMBLING
            locked.save(update_fields=['status'])

        try:
            self._assemble_zip(locked, staging_dir, partial=not locked.all_parts_done)
        except Exception as e:
            logger.error('GDPR archive assembly failed [request=%s]: %s', locked.pk, e)
            # Return the request to PROCESSING so the deadline sweep retries.
            locked.status = DataExportRequest.STATUS_PROCESSING
            locked.error  = str(e)
            locked.save(update_fields=['status', 'error'])
            raise

    def _assemble_zip(self, req: DataExportRequest, staging_dir: Path, partial: bool = False) -> None:
        staged_parts = self._download_bucket_parts(req, staging_dir)

        # Completeness is judged against the declared registry, not against
        # whatever happened to answer: an owner nobody declared cannot be
        # reported missing, so an unconfigured registry makes every export
        # partial by construction.
        registry = data_owner_report()
        missing = self._missing_services(req, registry)
        partial = partial or bool(missing) or bool(registry.problems)

        date_str = req.created_at.strftime('%Y-%m-%d')
        zip_root = f'export_{date_str}'

        # Built in the staging area (0700, local, about to be deleted), then
        # handed to the export store under a KEY. What lands on the row is
        # that key, never an absolute path: the download view runs in a
        # different process from this task, and a path is only meaningful
        # inside the container that wrote it.
        build_dir = _secure_mkdir(self._staging_root() / '.building')
        zip_path = build_dir / f'export_{req.pk}.zip'

        try:
            with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
                zf.writestr(f'{zip_root}/README.txt', self._build_readme(req, partial, missing))
                if staging_dir.exists():
                    for file in staging_dir.rglob('*'):
                        if file.is_file():
                            zf.write(file, f'{zip_root}/{file.relative_to(staging_dir)}')
            archive_key = export_store.save_archive(
                export_store.archive_key(req.correlation_id, req.pk), zip_path,
            )
        finally:
            zip_path.unlink(missing_ok=True)

        from stapel_core.comm import mutate_and_emit

        # READY flip + download token + ``user.export_ready`` are one outbox
        # unit (schemas/emits/user.export_ready.json): a failing emit rolls
        # the READY state back and propagates — an export consumers were
        # never told about must not silently exist (same discipline as
        # ``initiate_closure``). The email in ``_send_ready_notification``
        # below stays best-effort; the *event* is the contract.
        req.archive_path     = archive_key
        req.status           = DataExportRequest.STATUS_READY
        req.is_partial       = partial
        req.missing_services = missing
        with mutate_and_emit() as emit:
            req.save(update_fields=[
                'archive_path', 'status', 'is_partial', 'missing_services',
            ])
            token = req.generate_download_token()
            emit(
                'user.export_ready',
                {
                    'user_id': str(req.user_id),
                    'request_id': req.pk,
                    'download_expires_at': req.download_expires_at.isoformat(),
                    'is_partial': partial,
                    'missing_services': missing,
                },
                key=str(req.user_id),
            )

        # PII must not linger in the staging area once zipped.
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
        self._purge_bucket_parts(req, staged_parts)

        self._send_ready_notification(req, token)
        logger.info('GDPR export archive assembled [request=%s partial=%s missing=%s]',
                    req.pk, partial, missing)

    def _missing_services(self, req: DataExportRequest, registry) -> list[str]:
        """Expected sections with nothing in the archive, declared owners first."""
        delivered = set(
            req.parts.filter(status=DataExportPart.STATUS_DONE).values_list('service', flat=True)
        )
        expected = list(registry.names) + [
            s for s in (req.expected_services or []) if s not in registry.names
        ]
        return [s for s in expected if s not in delivered]

    def _download_bucket_parts(self, req: DataExportRequest, staging_dir: Path) -> list[int]:
        """Download parts uploaded to object storage into the local staging directory.

        Returns the pks of the parts whose bytes are now in the staging area
        — the only ones :meth:`_purge_bucket_parts` may delete from the
        peer's bucket once the archive exists.
        """
        from django.core.files.storage import default_storage

        staged: list[int] = []
        for part in req.parts.filter(status=DataExportPart.STATUS_DONE, bucket_path__isnull=False):
            dest_dir = staging_dir / part.service
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_file = dest_dir / 'export.json'
            if dest_file.exists():
                staged.append(part.pk)
                continue
            # Checked again here, not only at ingest: this row may predate the
            # rule or have been written by something other than the
            # orchestrator, and the bytes go straight into a user's download.
            if not is_safe_bucket_path(part.bucket_path, req.correlation_id):
                logger.error(
                    'GDPR part not downloaded: bucket_path fails the export key '
                    'contract [request=%s service=%s path=%s]',
                    req.pk, part.service, part.bucket_path,
                )
                continue
            try:
                with default_storage.open(part.bucket_path) as src:
                    dest_file.write_bytes(src.read())
                staged.append(part.pk)
            except Exception as e:
                logger.error('Failed to download GDPR part from bucket [service=%s path=%s]: %s',
                             part.service, part.bucket_path, e)
        return staged

    def _purge_bucket_parts(self, req: DataExportRequest, staged_parts: list[int]) -> None:
        """Delete the peer-uploaded slices now that they are inside the archive.

        They were never deleted before 0.7.0. A remote data owner writes its
        slice of a person's data to ``default_storage`` under
        ``gdpr/<correlation_id>/<service>/export.json``, and on the ordinary
        deployment ``default_storage`` is MEDIA_ROOT-backed — so those slices
        stayed in a served root forever, with nothing scheduled to remove
        them. Only parts this run actually staged are touched: a key the
        export gate refused belongs to somebody else and is not ours to
        delete (``gdpr.W014`` reports the exposure itself).
        """
        if not staged_parts:
            return
        from django.core.files.storage import default_storage

        for part in req.parts.filter(pk__in=staged_parts).exclude(bucket_path=None):
            try:
                if default_storage.exists(part.bucket_path):
                    default_storage.delete(part.bucket_path)
            except Exception as e:  # pragma: no cover - backend-dependent
                logger.error('Failed to delete GDPR export part from bucket '
                             '[request=%s service=%s path=%s]: %s',
                             req.pk, part.service, part.bucket_path, e)
                continue
            DataExportPart.objects.filter(pk=part.pk).update(bucket_path=None)

    def _send_ready_notification(self, req: DataExportRequest, token: str) -> None:
        try:
            from django.contrib.auth import get_user_model
            from stapel_core.notifications import request_notification
            user = get_user_model().objects.filter(pk=req.user_id).first()
            if user and getattr(user, 'email', None):
                request_notification(
                    email=user.email,
                    notification_type='gdpr.export_ready',
                    variables={
                        'download_url': self._build_download_url(token),
                        'expires_at': req.download_expires_at.isoformat() if req.download_expires_at else '',
                        'is_partial': req.is_partial,
                        'missing_services': req.missing_services,
                    },
                )
        except Exception as e:
            logger.error('Failed to send GDPR ready notification [request=%s]: %s', req.pk, e)

    def _build_download_url(self, token: str) -> str:
        """Where the user goes to spend the token.

        The default template parks the token in the URL *fragment*: browsers
        never send a fragment to a server, so it stays out of access logs,
        Referer headers and proxy traces — the leak paths the query-string
        form had.
        """
        frontend_url = getattr(settings, 'FRONTEND_URL', '').rstrip('/')
        template = gdpr_settings.DOWNLOAD_URL_TEMPLATE
        return template.format(frontend_url=frontend_url, token=token)

    def _build_readme(self, req: DataExportRequest, partial: bool, missing: list[str] | None = None) -> str:
        lines = [
            'Your personal data export',
            f'Requested: {req.created_at.strftime("%Y-%m-%d %H:%M UTC")}',
            '',
        ]
        if partial:
            if missing is None:
                missing = [p.service for p in req.parts.exclude(status=DataExportPart.STATUS_DONE)]
            lines += [
                'NOTE: This is a PARTIAL export. The following sections could not be',
                'included within the processing window, or hold data this deployment',
                'cannot currently account for:',
                *[f'  - {s}' for s in missing],
                'Please contact privacy@yourdomain.com to request the missing data.',
                '',
            ]
        done = [p.service for p in req.parts.filter(status=DataExportPart.STATUS_DONE)]
        lines += ['Included sections:', *[f'  - {s}' for s in done]]
        return '\n'.join(lines)

    def _staging_dir(self, request_id: int) -> Path:
        return self._staging_root() / str(request_id)

    def _staging_root(self) -> Path:
        return export_store.staging_root()

    def _archive_root(self) -> Path:
        return export_store.archive_root()

    # -------------------------------------------------------------------------
    # Account closure / deletion
    # -------------------------------------------------------------------------

    def initiate_closure(self, user_id: UserId, trigger: str = AccountClosureRequest.TRIGGER_MANUAL) -> AccountClosureRequest:
        """Create the closure request, deactivate the user, revoke sessions, announce.

        The row + deactivation + session revocation + ``user.deletion_initiated``
        emit are one outbox unit via ``mutate_and_emit()``: a failing emit
        rolls the mutation back and propagates (never swallowed) — a closure
        request that consumers were never told about (e.g.
        stapel-notifications deactivating contacts) must not silently exist.
        Callers that need best-effort semantics already wrap this call
        (``tasks.py``'s ``check_inactive_accounts``); the HTTP view surfaces
        it as a 500.

        Deactivation goes through :func:`stapel_gdpr.lifecycle.set_active`,
        never ``QuerySet.update``: the update path issues raw SQL, so the
        host's activation observers never fire and the closure propagates
        nowhere. Revocation raises
        :class:`~stapel_gdpr.errors.SessionRevocationUnavailable` when no
        seam resolves, which aborts the whole transaction — a closure that
        leaves every pre-closure access token alive is the defect this
        refuses to record.

        Raises ``ValueError``: ``legal_hold``, or ``closure_already_pending``
        when another closure is open or has just erased the account.
        """
        if LegalHold.is_held(user_id):
            raise ValueError('legal_hold')

        from stapel_core.comm import mutate_and_emit

        with mutate_and_emit() as emit:
            # One closure per account: whoever opens one holds the user row.
            erased = lifecycle.is_erased(user_id, lock=True)
            if erased or self._has_open_closure(user_id):
                raise ValueError('closure_already_pending')
            closure = AccountClosureRequest.objects.create(
                user_id=user_id,
                trigger=trigger,
                registry_version=data_owner_report().version,
            )
            lifecycle.set_active(user_id, False, reason='gdpr_closure')
            lifecycle.revoke_sessions(user_id, emit=emit)
            emit(
                'user.deletion_initiated',
                {
                    'user_id': str(user_id),
                    'trigger': trigger,
                    'grace_ends_at': closure.grace_ends_at.isoformat(),
                },
                key=str(user_id),
            )
        return closure

    def cancel_closure(self, user_id: UserId) -> AccountClosureRequest:
        """Cancel a closure that is still in ``grace``.

        Also after the grace period ended, as long as the worker has not
        claimed it, and when it is stuck because its account was reactivated.

        Emits ``user.deletion_cancelled`` — the mirror of the
        ``user.deletion_initiated`` this undoes. Without it a remote
        consumer that reacted to the initiation (stapel-notifications
        deactivating contacts, a service hiding content) had no way of
        learning the account came back and recovered only on its next sync
        with the source of truth, so a cancelled closure kept punishing the
        user for as long as that sync took.

        Mutation and emit are ONE outbox unit via ``mutate_and_emit()``: a
        failing emit rolls the cancellation back rather than leaving a
        reactivated account nobody downstream was told about.

        An account that another closure has erased is not reopened:
        ``ValueError('no_active_closure')``, as without a closure.
        """
        from stapel_core.comm import mutate_and_emit

        with mutate_and_emit() as emit:
            # Locked, so a cancellation and the worker's claim cannot both win.
            closure = AccountClosureRequest.objects.select_for_update().filter(
                user_id=user_id, status=AccountClosureRequest.STATUS_GRACE
            ).first()
            if not closure or lifecycle.is_erased(user_id, lock=True):
                raise ValueError('no_active_closure')
            closure.status       = AccountClosureRequest.STATUS_CANCELLED
            closure.cancelled_at = timezone.now()
            closure.erasure_stuck_at = None
            closure.erasure_last_error = ''
            closure.save(update_fields=[
                'status', 'cancelled_at', 'erasure_stuck_at', 'erasure_last_error',
            ])
            # Same seam as the deactivation, so ``user.reactivated`` fires and
            # consumers that suspended memberships lift them again.
            lifecycle.set_active(user_id, True)
            emit(
                'user.deletion_cancelled',
                {
                    'user_id': str(user_id),
                    'cancelled_at': closure.cancelled_at.isoformat(),
                    'trigger': closure.trigger,
                },
                key=str(user_id),
            )
        return closure

    def execute_deletion(self, closure: AccountClosureRequest) -> None:
        """Erase user data.

        Local (in-process) providers always run — in a monolith they are the
        whole deletion. Additionally a ``user.deleted`` Action is emitted so
        that comm subscribers / remote services erase their side (transport
        chosen by STAPEL_COMM: in-process, Kafka, ...). The closure is marked
        DELETED only when every local provider actually succeeded — a
        swallowed provider crash must not be recorded as a completed erasure.

        Every declared data owner claiming the ``account`` subject
        (STAPEL_GDPR["DATA_OWNERS"], plus the legacy
        REMOTE_DELETION_SERVICES) gets an ErasurePart and must produce a
        durable receipt: local owners when their provider returns, remote
        owners by confirming with a ``gdpr.section.erased`` action carrying
        this closure's correlation_id. The closure flips to DELETED only when
        the registry itself is trustworthy AND every part carries a receipt
        AND the primary user row itself was erased — never "immediately,
        because nothing was configured".

        ``local_erasure_done`` and the ``user.deleted`` emit are one outbox
        unit via ``mutate_and_emit()``: a failing emit rolls the flag back
        and propagates (never swallowed) — remote services rely on this
        event to erase their own section, so a closure must never be
        recorded as locally-erased without it having gone out.

        One run at a time: the closure is claimed with a compare-and-set
        UPDATE against the state *closure* was loaded with, and a call that
        loses it (another run is active, or one finished since the object was
        read) returns without doing anything. A run that fails leaves the
        closure DELETING with its next attempt time, and
        ``tasks.process_expired_grace_periods`` retries it; after
        ``ERASURE_MAX_ATTEMPTS`` failures it is marked stuck and waits for
        ``manage.py gdpr_stuck_erasures --redrive``.

        An account that is active again is not erased: its closure becomes
        stuck, in ``grace`` if the erasure had not begun, so that it can still
        be cancelled. Nor is one whose closure was cancelled.

        Does nothing while ``ACCOUNT_CLOSURE_PROCESSING_ENABLED`` is off. The grace
        period is NOT checked here: a direct call erases at once.
        """
        if not closure_processing_enabled():
            log_processing_disabled()
            return
        if LegalHold.is_held(closure.user_id):
            raise ValueError('legal_hold')
        if self._maybe_in_previous_release(closure.pk):
            logger.info(
                'GDPR erasure not started: a 0.9.6 worker may be running it [closure=%s]',
                closure.pk,
            )
            return

        if (closure.status == AccountClosureRequest.STATUS_GRACE
                and lifecycle.is_user_active(closure.user_id)):
            # Before the claim: `deleting` could not be cancelled any more.
            self._mark_stuck(closure, CODE_USER_ACTIVE)
            return

        registry = data_owner_report()
        prior_attempts = closure.erasure_attempts
        claim = self._claim_closure(closure, registry)
        if claim is None:
            return

        try:
            if lifecycle.is_user_active(closure.user_id):
                self._give_up(closure, claim, CODE_USER_ACTIVE, prior_attempts)
                return
            if closure.cancelled_at is not None:
                self._give_up(closure, claim, CODE_CANCELLED, prior_attempts)
                return
            self._run_claimed_erasure(closure, registry, claim, prior_attempts)
        except _ClaimLost:
            closure.refresh_from_db()
            # A receipt that finalized the closure also ends the claim.
            if closure.status == AccountClosureRequest.STATUS_DELETING:
                logger.warning(
                    'GDPR erasure run stopped, its claim was taken over [closure=%s]', closure.pk,
                )
        except Exception as e:
            try:
                self._record_attempt_failure(closure, claim, self._describe_failure(e, registry))
            except _ClaimLost:
                pass  # the original error is the one to report
            raise
        finally:
            closure.refresh_from_db()

    @staticmethod
    def _maybe_in_previous_release(closure_id: int) -> bool:
        return AccountClosureRequest.objects.filter(
            maybe_running_in_previous_release(), pk=closure_id,
        ).exists()

    @staticmethod
    def _unclaimed(closure: AccountClosureRequest):
        """The row of *closure*, if it is unchanged since read and nobody runs it."""
        return AccountClosureRequest.objects.filter(
            pk=closure.pk,
            status=closure.status,
            correlation_id=closure.correlation_id,
            erasure_stuck_at__isnull=True,
            erasure_attempts=closure.erasure_attempts,
            erasure_claim=closure.erasure_claim,
            erasure_next_attempt_at=closure.erasure_next_attempt_at,
        ).filter(Q(erasure_claim='') | Q(erasure_next_attempt_at__lte=timezone.now()))

    def _claim_closure(self, closure: AccountClosureRequest, registry) -> _Claim | None:
        """Take *closure* for one run. Returns the claim, or None.

        The attempt is counted here rather than on failure, so a run that
        kills its process still uses one up.
        """
        if closure.status not in (
            AccountClosureRequest.STATUS_GRACE, AccountClosureRequest.STATUS_DELETING,
        ):
            return None
        if closure.erasure_attempts >= _max_erasure_attempts():
            # The last attempt neither succeeded nor reported a failure: its
            # process died, or the owners it re-asked stayed silent.
            self._mark_stuck(closure, 'interrupted' if closure.erasure_claim else (
                closure.erasure_last_error or 'interrupted'
            ))
            return None

        claim = _Claim(
            token=str(uuid_lib.uuid4()),
            correlation_id=closure.correlation_id or str(uuid_lib.uuid4()),
        )
        if not self._unclaimed(closure).update(
            status=AccountClosureRequest.STATUS_DELETING,
            correlation_id=claim.correlation_id,
            registry_version=registry.version,
            erasure_claim=claim.token,
            erasure_attempts=closure.erasure_attempts + 1,
            erasure_next_attempt_at=timezone.now() + ERASURE_CLAIM_TTL,
        ):
            logger.info(
                'GDPR erasure not started: closure is stuck, running elsewhere '
                'or changed since it was read [closure=%s]', closure.pk,
            )
            closure.refresh_from_db()
            return None
        closure.refresh_from_db()
        return claim

    def _update_claimed(self, closure: AccountClosureRequest, claim: _Claim, **fields) -> None:
        """Write *fields* only while this run still owns the closure."""
        if not AccountClosureRequest.objects.filter(
            pk=closure.pk, erasure_claim=claim.token, correlation_id=claim.correlation_id,
            status=AccountClosureRequest.STATUS_DELETING,
        ).update(**fields):
            raise _ClaimLost

    def _renew_claim(self, closure: AccountClosureRequest, claim: _Claim) -> None:
        self._update_claimed(
            closure, claim, erasure_next_attempt_at=timezone.now() + ERASURE_CLAIM_TTL,
        )

    def _give_up(self, closure: AccountClosureRequest, claim: _Claim, code: str,
                 attempts: int) -> None:
        """End a run that must not erase anything: stuck at once, attempt returned."""
        self._update_claimed(
            closure, claim,
            erasure_claim='', erasure_attempts=attempts,
            erasure_last_error=code[:255], erasure_next_attempt_at=timezone.now(),
        )
        closure.refresh_from_db()
        self._mark_stuck(closure, code)

    def _mark_stuck(self, closure: AccountClosureRequest, code: str) -> bool:
        """The one transition to stuck: a human is needed. True if made here.

        The mark and ``gdpr.erasure.stuck`` are one unit. Without an outbox a
        raising subscriber rolls both back; the row stays due and the next
        worker run repeats the transition.
        """
        from stapel_core.comm import mutate_and_emit

        now, code = timezone.now(), code[:255]
        with mutate_and_emit() as emit:
            marked = self._unclaimed(closure).update(
                erasure_stuck_at=now, erasure_claim='',
                erasure_next_attempt_at=None, erasure_last_error=code,
            )
            if marked:
                payload = {
                    'closure_id': closure.pk,
                    'correlation_id': closure.correlation_id or '',
                    'attempts': closure.erasure_attempts,
                    'last_error': code,
                    'stuck_at': now.isoformat(),
                }
                emit('gdpr.erasure.stuck', payload, key=str(closure.pk))
                transaction.on_commit(lambda: self._report_stuck(payload))
        closure.refresh_from_db()
        return bool(marked)

    @staticmethod
    def _report_stuck(payload: dict) -> None:
        from stapel_core.observability import report_message

        logger.error(
            'GDPR erasure is STUCK after %s attempts and will not be retried until '
            'an operator runs gdpr_stuck_erasures --redrive %s [last_error=%s]',
            payload['attempts'], payload['closure_id'], payload['last_error'],
        )
        report_message(
            'GDPR erasure stuck', level='error',
            tags={'module': 'stapel_gdpr', 'closure_id': payload['closure_id']},
            context=payload,
        )

    @staticmethod
    def _open_local_parts(erasure: ErasureRequest, registry) -> None:
        """Give every declared local owner a receipt slot.

        One declared after the request was opened has none, and an owner
        without a slot could not be reported missing.
        """
        have = set(erasure.parts.values_list('owner', flat=True))
        now = timezone.now()
        ErasurePart.objects.bulk_create([
            ErasurePart(
                request=erasure, owner=owner.name, kind=ErasurePart.KIND_LOCAL,
                deadline=now + owner.timeout,
            )
            for owner in registry.owners_for(erasure.subject_type)
            if owner.is_local and owner.name not in have
        ], ignore_conflicts=True)

    @staticmethod
    def _unreceipted_local_owners(erasure: ErasureRequest, registry) -> list[str]:
        """Declared local owners without a receipt, whether or not they have a part."""
        done = set(erasure.parts.filter(
            state=ErasurePart.STATE_DONE,
        ).values_list('owner', flat=True))
        return sorted(
            owner.name for owner in registry.owners_for(erasure.subject_type)
            if owner.is_local and owner.name not in done
        )

    @staticmethod
    def _late_owner_code(owners: list[str]) -> str:
        return ','.join(f'{owner}:{CODE_LATE_OWNER}' for owner in owners)[:255]

    def _run_claimed_erasure(self, closure: AccountClosureRequest, registry,
                             claim: _Claim, prior_attempts: int) -> None:
        """One attempt, from wherever the previous one stopped."""
        user_id        = closure.user_id
        correlation_id = closure.correlation_id

        # The account is one subject among several. Its erasure request is
        # created here, at grace end — the closure keeps owning the
        # cancellable grace, the ErasureRequest owns the receipts ledger the
        # DELETED flip is checked against, exactly as it does for an entity.
        # A retry reuses the existing request: its correlation_id is unique
        # and its parts are the receipts already collected. An erasure requested
        # without a closure brings its request along, queued.
        erasure = ErasureRequest.objects.filter(correlation_id=correlation_id).first()
        if erasure is None and closure.identity_erased_at is not None:
            # 0.9.6 replaced the correlation id of an erased account and died.
            # Announcing it now would run local providers against tombstones.
            local = sorted(o.name for o in registry.owners_for(SUBJECT_ACCOUNT) if o.is_local)
            if local:
                self._give_up(closure, claim, self._late_owner_code(local), prior_attempts)
                return
        if erasure is None:
            erasure = self.request_erasure(
                SUBJECT_ACCOUNT,
                str(user_id),
                requested_by=user_id,
                origin=(ErasureRequest.ORIGIN_INACTIVITY
                        if closure.trigger == AccountClosureRequest.TRIGGER_INACTIVITY
                        else ErasureRequest.ORIGIN_USER),
                correlation_id=correlation_id,
                closure=closure,
                grace_ends_at=closure.grace_ends_at,
            )
        elif erasure.state == ErasureRequest.STATE_QUEUED:
            self._announce_queued(erasure, registry)

        # A request certified by a run that stopped before closing the account
        # has nothing left to prove.
        if erasure.state != ErasureRequest.STATE_DELETED:
            self._open_local_parts(erasure, registry)
            if closure.identity_erased_at is not None:
                late = self._unreceipted_local_owners(erasure, registry)
                if late:
                    # Its provider would look for an e-mail that is gone, find
                    # nothing and report success. Asking again over comm would
                    # run the same provider through core's bridge.
                    self._give_up(closure, claim, self._late_owner_code(late), prior_attempts)
                    return

        if closure.identity_erased_at is None:
            lifecycle.clear_unproven_placeholder(user_id)
            # Re-registration hashes must be captured BEFORE erasure destroys
            # the identifiers.
            self._store_reregistration_hashes(user_id)

        failed = self._run_deletion_inprocess(closure, erasure, registry, claim)
        if closure.identity_erased_at is None and not gdpr_settings.ALLOW_ERASURE_WITHOUT_RECEIPTS:
            # Once the identity is gone these owners could never be erased.
            for owner in self._unreceipted_local_owners(erasure, registry):
                failed.setdefault(owner, 'NotRegistered')
        if failed:
            self._record_attempt_failure(closure, claim, failed)
            return

        # The primary user row is erased last among the local work: the
        # providers above look the user up by email/phone to find their own
        # rows, and re-registration hashes were already taken. It is erased
        # here rather than at finalization so a remote owner's silence can
        # never leave the person on file indefinitely. One transaction with
        # its mark: an erased row without the mark would let a late provider
        # run against tombstones.
        if closure.identity_erased_at is None:
            try:
                with transaction.atomic():
                    self._lock_erasure(erasure.pk)
                    self._update_claimed(
                        closure, claim, identity_erased_at=timezone.now(),
                        erasure_next_attempt_at=timezone.now() + ERASURE_CLAIM_TTL,
                    )
                    lifecycle.erase_identity(user_id)
                    self._record_placeholder(closure)
            except _ClaimLost:
                raise
            except Exception as e:
                logger.error(
                    'GDPR primary identity erasure failed [closure=%s error=%s]',
                    closure.pk, type(e).__name__,
                )
                self._record_attempt_failure(
                    closure, claim, {'primary_identity': type(e).__name__},
                )
                return

        local_completed_now = not closure.local_erasure_done
        if local_completed_now:
            from stapel_core.comm import mutate_and_emit

            with mutate_and_emit() as emit:
                # Without an outbox the emit runs its subscribers right here,
                # and their receipts lock the request: take that lock before
                # the closure row, as everywhere else.
                self._lock_erasure(erasure.pk)
                # Never reset, and committed with the emit: this flag is what
                # keeps retries from emitting `user.deleted` again.
                self._update_claimed(closure, claim, local_erasure_done=True)
                # DEPRECATED, removed in 0.6.0: `gdpr.erasure.requested` already
                # went out when the erasure was created and carries the subject
                # pair this event cannot express. It keeps firing for one minor
                # so a fleet mid-upgrade never has an owner listening to nothing.
                emit(
                    'user.deleted',
                    {
                        'user_id': str(user_id),
                        'correlation_id': correlation_id,
                        'trigger': closure.trigger,
                    },
                    key=str(user_id),
                )

        self._maybe_finalize(erasure)
        # Receipts are a new phase with a full budget of its own.
        self._settle_waiting(
            closure, erasure, registry, claim,
            prior_attempts=0 if local_completed_now else prior_attempts,
            count_timeout=not local_completed_now,
        )

    def _settle_waiting(self, closure: AccountClosureRequest, erasure: ErasureRequest,
                        registry, claim: _Claim, *, prior_attempts: int,
                        count_timeout: bool) -> None:
        """Release a run whose local work is done: finished, waiting or failed."""
        closure.refresh_from_db()
        if closure.status != AccountClosureRequest.STATUS_DELETING:
            return
        erasure.refresh_from_db()
        silent = erasure.unanswered_owners
        if not silent:
            # Every owner answered and the erasure still cannot be certified.
            undeclared = mirrors.undeclared_for(erasure, registry)
            self._record_attempt_failure(closure, claim, (
                {'primary_identity': 'NotErased'} if lifecycle.unerased_fields(closure.user_id)
                else {'registry': 'NotCertifiable'} if registry.problems
                else dict.fromkeys(undeclared, 'NotDeclared') or {'receipts': 'NotCertifiable'}
            ))
            return

        attempts, error = prior_attempts, ''
        if erasure.state == ErasureRequest.STATE_TIMEOUT:
            # Asking silent owners again spends the attempt taken at claim
            # time; merely waiting for them gives it back.
            self._renew_claim(closure, claim)
            self._reopen_timed_out(erasure.pk)
            closure.refresh_from_db()
            if closure.status != AccountClosureRequest.STATUS_DELETING:
                return
            if count_timeout:
                attempts = closure.erasure_attempts
            error = ','.join(f'{owner}:Timeout' for owner in silent)[:255]
            logger.error(
                'GDPR erasure owners silent, asked again [closure=%s owners=%s attempt=%s/%s]',
                closure.pk, silent, attempts, _max_erasure_attempts(),
            )
            for owner in silent:
                metrics.count_failure(owner)

        # Look again once the last open part is overdue; a receipt that
        # arrives earlier finalizes the closure by itself.
        deadlines = [
            d for d in erasure.parts.filter(state=ErasurePart.STATE_PENDING)
            .values_list('deadline', flat=True) if d
        ]
        self._update_claimed(
            closure, claim,
            erasure_claim='',
            erasure_attempts=attempts,
            erasure_last_error=error,
            erasure_next_attempt_at=max([*deadlines, timezone.now() + ERASURE_BACKOFF_BASE]),
        )

    @staticmethod
    def _describe_failure(exc: Exception, registry) -> dict[str, str]:
        """``{what failed: exception class}`` for an attempt that raised.

        Without an outbox a subscriber that raises surfaces here as
        ``ActionDeliveryError``, which does not say which one it was. The
        entry is then ``dispatch(<in-process owners it can have been>)``; comm
        logs the failing handler with its traceback.
        """
        from stapel_core.comm.exceptions import ActionDeliveryError
        from stapel_core.gdpr import registered_gdpr_owners

        if not isinstance(exc, ActionDeliveryError):
            return {'orchestrator': type(exc).__name__}
        in_process = registered_gdpr_owners()
        names = [o.name for o in registry.owners_for(SUBJECT_ACCOUNT) if o.name in in_process]
        kinds = '|'.join(sorted({type(e).__name__ for e in exc.errors}))
        return {f'dispatch({"|".join(names)})' if names else 'dispatch': kinds}

    def _record_attempt_failure(self, closure: AccountClosureRequest, claim: _Claim,
                                failed: dict[str, str]) -> None:
        """Persist a failed attempt: back off, or stop at the cap.

        The failure is written before the stuck transition, so a transition
        that fails to be announced is repeated by the next run.
        """
        now = timezone.now()
        attempts, cap = closure.erasure_attempts, _max_erasure_attempts()
        stuck = attempts >= cap
        code = ','.join(f'{name}:{kind}' for name, kind in failed.items())[:255]
        self._update_claimed(
            closure, claim,
            erasure_claim='',
            erasure_last_error=code,
            erasure_next_attempt_at=now if stuck else now + _erasure_backoff(attempts),
        )
        for name, kind in failed.items():
            metrics.count_failure(name)
            logger.error(
                'GDPR erasure attempt failed [closure=%s provider=%s error=%s attempt=%s/%s]',
                closure.pk, name, kind, attempts, cap,
            )
        if stuck:
            closure.refresh_from_db()
            self._mark_stuck(closure, code)

    def _reset_retry_budget(self, closure_id: int, *, erase_active_user: bool = False) -> bool:
        """Clear stuck/attempts for an operator re-drive. False while a run is active.

        *erase_active_user* also admits a closure stuck in ``grace`` and drops
        an earlier cancellation.
        """
        rows = Q(status=AccountClosureRequest.STATUS_DELETING)
        decision = {}
        if erase_active_user:
            rows |= Q(status=AccountClosureRequest.STATUS_GRACE, erasure_stuck_at__isnull=False)
            decision['cancelled_at'] = None
        return bool(AccountClosureRequest.objects.filter(rows, pk=closure_id).filter(
            Q(erasure_claim='') | Q(erasure_next_attempt_at__lte=timezone.now()),
        ).update(
            erasure_attempts=0, erasure_next_attempt_at=timezone.now(),
            erasure_claim='', erasure_stuck_at=None, **decision,
        ))

    def redrive_closure(self, closure_id: int, *,
                        erase_active_user: bool = False) -> AccountClosureRequest:
        """Run one unfinished account erasure now, with a fresh attempt budget.

        Raises ``ValueError``: ``unknown_closure``, ``not_deleting``,
        ``closure_processing_disabled``, ``legal_hold``, ``user_active``,
        ``closure_cancelled``, or ``erasure_running`` while another run owns it.
        A failure of the attempt itself is recorded on the returned closure.

        *erase_active_user* is the operator's decision to erase an account that
        was reactivated or whose closure was cancelled: it is closed again
        first, sessions included, and the cancellation is dropped, so a later
        automatic attempt does not stop at the same question.
        """
        closure = AccountClosureRequest.objects.filter(pk=closure_id).first()
        if closure is None:
            raise ValueError('unknown_closure')
        stuck_in_grace = (closure.status == AccountClosureRequest.STATUS_GRACE
                          and closure.is_erasure_stuck)
        if closure.status != AccountClosureRequest.STATUS_DELETING and not stuck_in_grace:
            raise ValueError('not_deleting')
        if not closure_processing_enabled():
            raise ValueError('closure_processing_disabled')
        if LegalHold.is_held(closure.user_id):
            raise ValueError('legal_hold')
        active = lifecycle.is_user_active(closure.user_id)
        if (active or stuck_in_grace) and not erase_active_user:
            raise ValueError('user_active')
        if closure.cancelled_at is not None and not erase_active_user:
            raise ValueError('closure_cancelled')
        if self._maybe_in_previous_release(closure.pk):
            raise ValueError('erasure_running')

        from stapel_core.comm import mutate_and_emit

        with mutate_and_emit() as emit:
            if not self._reset_retry_budget(closure.pk, erase_active_user=erase_active_user):
                raise ValueError('erasure_running')
            if active:
                lifecycle.set_active(closure.user_id, False, reason='gdpr_closure')
                lifecycle.revoke_sessions(closure.user_id, emit=emit)
        closure.refresh_from_db()
        try:
            self.execute_deletion(closure)
        except Exception as e:
            logger.error(
                'GDPR erasure re-drive failed [closure=%s error=%s]',
                closure.pk, type(e).__name__,
            )
        closure.refresh_from_db()
        return closure

    # -------------------------------------------------------------------------
    # Subject-scoped erasure
    # -------------------------------------------------------------------------

    def request_erasure(
        self,
        subject_type: str,
        subject_key: str,
        *,
        workspace_id: str | None = None,
        requested_by: UserId | None = None,
        origin: str = ErasureRequest.ORIGIN_USER,
        correlation_id: str | None = None,
        closure: AccountClosureRequest | None = None,
        grace_ends_at=None,
        source_request: ErasureRequest | None = None,
        restored_from=None,
        note: str = '',
        idempotency_key: str = '',
        close_active_account: bool = False,
    ) -> ErasureRequest:
        """Open an erasure for one subject and dispatch it to its owners.

        The same call for an account, a workspace, a meeting, a recording, a
        document or a file: the row, one receipt slot per owner that claims
        this subject type, and one ``gdpr.erasure.requested`` action — as one
        outbox unit, so an erasure consumers were never told about cannot
        exist. Owners that do not claim the type get no part and therefore
        never block it (a recording waits for recordings and media, not for
        billing).

        **An account whose user row still names a person is closed.** Only a
        closure revokes sessions, keeps the re-registration hashes and erases
        the identity, so this call opens one without a grace period and runs it
        at once; what it could not finish, the worker retries like any closure.
        When the row is already erased, not in this service, or a guest's with
        every identity field empty, the owners are asked without a closure.

        **An active account is refused** (``ValueError('account_active')``)
        unless *close_active_account* is True: somebody may be using it, and
        this cannot be undone.

        Raises ``ValueError('unknown_subject_type')`` for a type outside
        ``STAPEL_GDPR["SUBJECT_TYPES"]`` — a typo'd subject would otherwise
        produce a request no owner can ever answer, which looks exactly like
        an owner that went silent. For an account also ``legal_hold``,
        ``account_active``, and ``closure_already_pending`` when an open closure
        is going to erase it.

        ``idempotency_key`` is for callers that reach this from ANOTHER
        service (``gdpr.erasure.open`` / ``gdpr.erasure.request``): a repeat
        of the same key returns the request that already exists — same row,
        no second set of parts, no second announcement — because at-least-once
        delivery makes a redelivery indistinguishable from a second decision.
        Empty (the default) opts out, which is right for every in-process
        caller and for the restore re-queue, whose idempotency is the
        ``(origin, source_request)`` constraint instead.
        """
        if subject_type not in subject_types():
            raise ValueError('unknown_subject_type')

        from django.db import IntegrityError
        from stapel_core.comm import mutate_and_emit

        idempotency_key = str(idempotency_key or '')
        if idempotency_key:
            existing = ErasureRequest.objects.filter(
                idempotency_key=idempotency_key,
            ).first()
            if existing is not None:
                logger.info(
                    'GDPR erasure already open for idempotency key %s '
                    '[correlation=%s subject=%s:%s]',
                    idempotency_key, existing.correlation_id,
                    existing.subject_type, existing.subject_key,
                )
                return existing

        registry = data_owner_report()
        close_account = False
        bare_account = subject_type == SUBJECT_ACCOUNT and closure is None
        if bare_account and self._is_held(subject_key):
            raise ValueError('legal_hold')
        correlation_id = correlation_id or str(uuid_lib.uuid4())

        try:
            with mutate_and_emit() as emit:
                if bare_account and lifecycle.unerased_fields(subject_key, lock=True):
                    # Decided under the lock on the user row, so that two calls
                    # for one account cannot both find it open.
                    close_account = True
                    closure = self._open_immediate_closure(
                        emit, subject_key, correlation_id, origin, registry,
                        close_active_account=close_active_account,
                    )
                request = ErasureRequest.objects.create(
                    subject_type=subject_type,
                    subject_key=str(subject_key),
                    workspace_id=str(workspace_id) if workspace_id else None,
                    requested_by=requested_by,
                    origin=origin,
                    grace_ends_at=grace_ends_at,
                    correlation_id=correlation_id,
                    registry_version=registry.version,
                    state=(ErasureRequest.STATE_QUEUED if close_account
                           else ErasureRequest.STATE_ERASING),
                    closure=closure,
                    source_request=source_request,
                    restored_from=restored_from,
                    note=note,
                    idempotency_key=idempotency_key,
                )
                if close_account:
                    # The slots exist from the start: a request without any
                    # would look answered to a worker of an earlier release.
                    self._open_parts(request, registry, asked=False)
                else:
                    self._announce(emit, request, registry)
        except (IntegrityError, ValueError):
            # Two deliveries of the same key raced past the pre-check. The
            # loser's whole transaction rolled back — row, parts and outbox
            # event together — so returning the winner is the same answer it
            # would have got a millisecond later.
            if idempotency_key:
                winner = ErasureRequest.objects.filter(
                    idempotency_key=idempotency_key,
                ).first()
                if winner is not None:
                    return winner
            raise
        logger.info(
            'GDPR erasure requested [correlation=%s subject=%s:%s owners=%s]',
            request.correlation_id, subject_type, subject_key,
            [o.name for o in registry.owners_for(subject_type)],
        )
        if close_account:
            try:
                self.execute_deletion(closure)
            except Exception as e:
                # On record on the closure; the worker retries it.
                logger.error(
                    'GDPR account erasure not finished [closure=%s error=%s]',
                    closure.pk, type(e).__name__,
                )
            request = ErasureRequest.objects.get(pk=request.pk)
        return request

    @staticmethod
    def _is_held(subject_key: str) -> bool:
        try:
            return LegalHold.is_held(subject_key)
        except (ValueError, ValidationError):
            return False  # not a user id

    @staticmethod
    def _has_open_closure(user_id: UserId) -> bool:
        return AccountClosureRequest.objects.filter(user_id=user_id, status__in=[
            AccountClosureRequest.STATUS_GRACE, AccountClosureRequest.STATUS_DELETING,
        ]).exists()

    def _open_immediate_closure(self, emit, user_id: UserId, correlation_id: str, origin: str,
                                registry, *, close_active_account: bool) -> AccountClosureRequest:
        """Close an account that somebody ordered erased: no grace to cancel.

        The first half of :meth:`initiate_closure`, in the caller's transaction
        and under its lock on the user row, with the closure ``deleting`` and
        due from the start.
        """
        if self._has_open_closure(user_id):
            raise ValueError('closure_already_pending')
        if not close_active_account and lifecycle.is_user_active(user_id):
            raise ValueError('account_active')
        trigger = {
            ErasureRequest.ORIGIN_INACTIVITY: AccountClosureRequest.TRIGGER_INACTIVITY,
            ErasureRequest.ORIGIN_ADMIN: AccountClosureRequest.TRIGGER_PLATFORM,
            ErasureRequest.ORIGIN_RESTORE_REQUEUE: AccountClosureRequest.TRIGGER_PLATFORM,
        }.get(origin, AccountClosureRequest.TRIGGER_MANUAL)
        now = timezone.now()
        closure = AccountClosureRequest.objects.create(
            user_id=user_id, trigger=trigger, correlation_id=correlation_id,
            status=AccountClosureRequest.STATUS_DELETING, grace_ends_at=now,
            # Set, so that it is not taken for a run of 0.9.6.
            erasure_next_attempt_at=now, registry_version=registry.version,
        )
        lifecycle.set_active(user_id, False, reason='gdpr_closure')
        lifecycle.revoke_sessions(user_id, emit=emit)
        emit(
            'user.deletion_initiated',
            {
                'user_id': str(user_id),
                'trigger': trigger,
                'grace_ends_at': now.isoformat(),
            },
            key=str(user_id),
        )
        return closure

    @staticmethod
    def _open_parts(request: ErasureRequest, registry, *, asked: bool) -> None:
        """One receipt slot per claiming owner. No deadline until they are asked."""
        now = timezone.now()
        ErasurePart.objects.bulk_create([
            ErasurePart(
                request=request,
                owner=owner.name,
                kind=(ErasurePart.KIND_LOCAL if owner.is_local
                      else ErasurePart.KIND_REMOTE),
                deadline=now + owner.timeout if asked else None,
            )
            for owner in registry.owners_for(request.subject_type)
        ], ignore_conflicts=True)

    def _announce(self, emit, request: ErasureRequest, registry) -> None:
        """Ask every claiming owner."""
        self._open_parts(request, registry, asked=True)
        if request.subject_type == SUBJECT_ACCOUNT:
            mirrors.refresh_holds(request, registry)
        self._emit_erasure_requested(emit, request)

    def _announce_queued(self, request: ErasureRequest, registry) -> None:
        """Ask the owners of an account erasure whose closure just started."""
        from stapel_core.comm import mutate_and_emit

        with mutate_and_emit() as emit:
            request.state = ErasureRequest.STATE_ERASING
            request.registry_version = registry.version
            request.save(update_fields=['state', 'registry_version'])
            request.parts.filter(state=ErasurePart.STATE_PENDING).delete()
            self._announce(emit, request, registry)
        request.refresh_from_db()

    def mark_section_erased(
        self,
        correlation_id: str,
        service: str,
        receipt_id: str = '',
        counts: dict | None = None,
        *,
        over_comm: bool = False,
        sender: str = '',
    ) -> None:
        """Record an owner's erasure receipt; finalize when it was the last.

        An unknown owner is NOT accepted as a receipt: a confirmation from a
        name nobody declared proves nothing about the owners that were.

        *over_comm* marks a ``gdpr.section.erased`` delivery. One from a local
        owner after the identity was erased is refused: core's provider bridge
        ran its provider, which could no longer find the user's rows. One that
        already has its receipt only repeats it. An operator who erased that
        owner's data by hand calls this directly.

        An ``identity_mirror`` receipt counts for the service that sent it: the
        one in the owner name, else *sender*. See :mod:`stapel_gdpr.mirrors`.
        """
        # The request row is locked before the part is written: two last
        # receipts landing together would otherwise each see the other's part
        # still pending, and neither would finalize.
        with transaction.atomic():
            request = ErasureRequest.objects.select_for_update().filter(
                correlation_id=correlation_id,
            ).first()
            if request is None:
                logger.warning('gdpr.section.erased for unknown correlation_id=%s owner=%s',
                               correlation_id, service)
                return

            if over_comm and self._is_late_local_receipt(request, service):
                logger.error(
                    'gdpr.section.erased refused: local owner answered after the identity '
                    'was erased [correlation=%s owner=%s]', correlation_id, service,
                )
                return

            if request.subject_type == SUBJECT_ACCOUNT and mirrors.is_mirror(service):
                self._record_mirror_receipt(request, service, sender, receipt_id, counts)
                self._maybe_finalize(request)
                if not closure_processing_enabled():
                    self._finish_when_enabled(request)
                return

            updated = ErasurePart.objects.filter(
                request=request, owner=service,
            ).exclude(state=ErasurePart.STATE_DONE).update(
                state=ErasurePart.STATE_DONE,
                receipt_id=receipt_id or f'{service}:{correlation_id}',
                receipt_at=timezone.now(),
                counts=counts or {},
            )
            if not updated:
                logger.debug('GDPR erasure part already done or unknown [correlation=%s owner=%s]',
                             correlation_id, service)
                return

            self._maybe_finalize(request)
            if not closure_processing_enabled():
                self._finish_when_enabled(request)

    def _record_mirror_receipt(self, request: ErasureRequest, owner: str, sender: str,
                               receipt_id: str, counts: dict | None) -> None:
        """Store one service's receipt and close the parts it completes.

        The caller holds the request's row lock. The first receipt of a service
        is the record; a repeated one changes nothing.
        """
        registry = data_owner_report()
        service = mirrors.sender_of(owner, sender)
        undeclared = service not in mirrors.covered_services(registry)
        _, created = MirrorReceipt.objects.get_or_create(
            request=request, owner=owner[:128], service=service[:128],
            defaults={
                'receipt_id': (receipt_id or f'{owner}:{request.correlation_id}')[:128],
                'counts': counts or {},
            },
        )
        if undeclared:
            # First end what an earlier inventory held: the new hold must carry
            # the present version.
            if request.state != ErasureRequest.STATE_DELETED:
                mirrors.refresh_holds(request, registry)
            mirrors.hold(request, registry, {service: MirrorHold.REASON_RECEIPT})
        if created and (undeclared or not service):
            logger.error(
                'gdpr.section.erased from %s [correlation=%s owner=%s]: %s',
                service or 'an unnamed service', request.correlation_id, owner,
                'no declared data owner stands for it, the erasure is not complete'
                if undeclared else 'the receipt closes nothing',
            )
        self._sync_mirror_parts(request, registry)

    def _sync_mirror_parts(self, request: ErasureRequest, registry) -> bool:
        """Make the mirror parts and holds say what the stored receipts prove.

        The caller holds the request's row lock. A mirror declared after the
        request was opened gets its part here, and is asked unless its receipt
        is already stored. A shared part is done once every service behind it
        has answered; one that an earlier release closed on the first receipt is
        opened again. A part under a service's own name is never reopened.

        Returns True when owners were asked. Without an outbox they may have
        answered by then, and *request* is stale.
        """
        if (request.subject_type != SUBJECT_ACCOUNT
                or request.state == ErasureRequest.STATE_DELETED):
            return False
        now = timezone.now()
        opened = []
        parts = {p.owner: p for p in request.parts.all() if mirrors.is_mirror(p.owner)}
        for owner in mirrors.mirror_owners(registry):
            if owner.name not in parts:
                parts[owner.name] = ErasurePart.objects.create(
                    request=request, owner=owner.name, deadline=now + owner.timeout,
                    kind=ErasurePart.KIND_LOCAL if owner.is_local else ErasurePart.KIND_REMOTE,
                )
                opened.append(owner.name)

        confirmed = mirrors.confirmed_services(request)
        for part in parts.values():
            awaited = mirrors.awaited_services(part.owner, registry)
            proven = bool(awaited) and confirmed.issuperset(awaited)
            if part.state == ErasurePart.STATE_DONE:
                if proven or not mirrors.is_shared(part.owner):
                    continue
                owner = registry.owner(part.owner)
                timeout = owner.timeout if owner else timedelta(
                    hours=float(gdpr_settings.OWNER_TIMEOUT_HOURS or 24),
                )
                MirrorReceipt.objects.get_or_create(
                    request=request, owner=part.owner, service='',
                    defaults={
                        'receipt_id': part.receipt_id, 'counts': part.counts,
                        'received_at': part.receipt_at or now,
                    },
                )
                part.state, part.receipt_id, part.receipt_at = ErasurePart.STATE_PENDING, '', None
                part.counts, part.deadline = {}, now + timeout
                part.note = 'reopened: closed without a receipt from every service behind this name'
                part.save(update_fields=[
                    'state', 'receipt_id', 'receipt_at', 'counts', 'deadline', 'note',
                ])
            elif proven:
                receipts = {
                    r.service: r for r in request.mirror_receipts.filter(service__in=awaited)
                }
                single = receipts.get(awaited[0]) if len(awaited) == 1 else None
                part.state = ErasurePart.STATE_DONE
                part.receipt_id = (
                    single.receipt_id if single else f'{part.owner}:{request.correlation_id}'
                )[:128]
                part.receipt_at = now
                part.counts = (
                    single.counts if single else {s: r.counts for s, r in receipts.items()}
                )
                part.save(update_fields=['state', 'receipt_id', 'receipt_at', 'counts'])

        mirrors.refresh_holds(request, registry)
        silent = [name for name in opened if parts[name].state != ErasurePart.STATE_DONE]
        return bool(silent) and self._ask_new_owners(request, registry, silent)

    def _ask_new_owners(self, request: ErasureRequest, registry, owners: list[str]) -> bool:
        """Announce an open erasure again, for owners declared since.

        Not while a re-drive would be refused. An owner that is not asked here
        times out and is asked by the next re-drive.
        """
        from stapel_core.comm import mutate_and_emit

        if request.closure_id is not None and not closure_processing_enabled():
            return False
        if self._redrive_blocker(request, registry):
            return False
        try:
            with mutate_and_emit() as emit:
                self._emit_erasure_requested(emit, request)
        except Exception as e:
            logger.error(
                'GDPR erasure owners not asked [correlation=%s owners=%s error=%s]',
                request.correlation_id, owners, type(e).__name__,
            )
            return False
        logger.info('GDPR erasure owners declared since, asked [correlation=%s owners=%s]',
                    request.correlation_id, owners)
        return True

    @staticmethod
    def _emit_erasure_requested(emit, request: ErasureRequest) -> None:
        emit(
            'gdpr.erasure.requested',
            {
                'request_id': request.pk,
                'correlation_id': request.correlation_id,
                'subject_type': request.subject_type,
                'subject_key': request.subject_key,
                'workspace_id': request.workspace_id or '',
                'requested_by': str(request.requested_by) if request.requested_by else '',
                'origin': request.origin,
                'due_at': request.due_at.isoformat(),
            },
            key=request.correlation_id,
        )

    @staticmethod
    def _is_late_local_receipt(request: ErasureRequest, name: str) -> bool:
        closure = request.closure
        if closure is None or closure.identity_erased_at is None:
            return False
        if request.parts.filter(owner=name, state=ErasurePart.STATE_DONE).exists():
            return False
        owner = data_owner_report().owner(name)
        return owner is not None and owner.is_local

    @staticmethod
    def _finish_when_enabled(request: ErasureRequest) -> None:
        """The last receipt arrived while processing is off: make the closure
        due, with a fresh budget, so the first run after enabling closes it."""
        if request.closure_id is None or request.unreceipted_owners:
            return
        AccountClosureRequest.objects.filter(
            pk=request.closure_id, status=AccountClosureRequest.STATUS_DELETING,
            correlation_id=request.correlation_id,
            local_erasure_done=True, identity_erased_at__isnull=False, erasure_claim='',
        ).update(
            erasure_next_attempt_at=timezone.now(), erasure_attempts=0, erasure_stuck_at=None,
        )

    def _record_local_receipt(self, request: ErasureRequest, registry, section: str) -> None:
        """Write the receipt of a local owner whose provider just ran.

        An owner declared local but never registered has no provider to run,
        so it never gets here — silence must not be mistaken for success.
        """
        owner = registry.owner(section)
        if owner is None or not owner.is_local or not owner.claims(request.subject_type):
            return
        if request.subject_type == SUBJECT_ACCOUNT and mirrors.is_shared(section):
            from stapel_core.comm.config import service_name

            with transaction.atomic():
                self._lock_erasure(request.pk)
                self._record_mirror_receipt(
                    request, section, service_name(),
                    f'{LOCAL_RECEIPT_PREFIX}{timezone.now().isoformat()}', None,
                )
            return
        part = request.parts.filter(owner=section).first()
        if part and part.state != ErasurePart.STATE_DONE:
            part.record_receipt()

    @staticmethod
    def _still_in_flight(request, blockers: list[str], registry) -> bool:
        """Are the missing receipts ones that can still arrive?

        True only when EVERY blocker is "this owner has not answered yet" and
        every outstanding part is inside its deadline. A registry problem
        (an owner nobody declared, a provider that never registered) is never
        in flight: nothing about waiting longer will fix it.
        """
        if registry.problems:
            return False
        if not request.unreceipted_owners:
            return False
        # Exactly one blocker, and it is the unreceipted-owners line this
        # method is about. Anything else means something other than waiting.
        if len(blockers) != 1 or not blockers[0].startswith(
            'owners without an erasure receipt:'
        ):
            return False
        now = timezone.now()
        outstanding = request.parts.exclude(state=ErasurePart.STATE_DONE)
        for part in outstanding:
            if part.deadline and part.deadline <= now:
                return False
        return True

    def _maybe_finalize(self, request: ErasureRequest) -> None:
        """Flip the erasure to DELETED only against a full set of receipts.

        Fails CLOSED, and that is the point: the pre-registry version
        finalized as soon as the local providers returned and the (empty)
        remote list was vacuously satisfied, so a deployment with one
        registered provider marked accounts DELETED while every other store
        kept the data. The request stays ERASING — visible, retryable, and
        honest — until every claiming owner produced a receipt against a
        registry that is itself sound. The named override is
        ``ALLOW_ERASURE_WITHOUT_RECEIPTS``.

        A TIMEOUT request is still finalizable: a late receipt that completes
        the set proves the erasure as well as a punctual one does.

        Decided and written under the request and closure row locks, so
        concurrent receipts and workers produce one DELETED flip.
        """
        with transaction.atomic():
            self._lock_erasure(request.pk)
            request.refresh_from_db()
            if request.closure_id is not None:
                request.closure = AccountClosureRequest.objects.select_for_update().get(
                    pk=request.closure_id,
                )
            self._finalize_locked(request)

    @staticmethod
    def _lock_erasure(request_id: int) -> None:
        ErasureRequest.objects.select_for_update().filter(pk=request_id).first()

    @staticmethod
    def _close(closure: AccountClosureRequest, completed_at, waived: bool) -> None:
        closure.status                  = AccountClosureRequest.STATUS_DELETED
        closure.deleted_at              = completed_at
        closure.completeness_waived     = waived
        closure.issuer_unconfirmed      = not lifecycle.issuer_confirmed()
        closure.erasure_claim           = ''
        closure.erasure_next_attempt_at = None
        closure.erasure_last_error      = ''
        closure.erasure_stuck_at        = None
        closure.save(update_fields=[
            'status', 'deleted_at', 'completeness_waived', 'issuer_unconfirmed',
            'erasure_claim', 'erasure_next_attempt_at', 'erasure_last_error',
            'erasure_stuck_at',
        ])
        logger.info(
            'GDPR account deletion completed [closure=%s correlation=%s registry=%s waived=%s '
            'issuer_unconfirmed=%s]',
            closure.pk, closure.correlation_id, closure.registry_version, waived,
            closure.issuer_unconfirmed,
        )

    def _finalize_locked(self, request: ErasureRequest) -> None:
        closure = request.closure
        already_certified = request.state == ErasureRequest.STATE_DELETED
        if already_certified and closure is None:
            return

        if closure is not None:
            if closure.status != AccountClosureRequest.STATUS_DELETING:
                return
            if closure.correlation_id != request.correlation_id:
                # Superseded: a 0.9.6 worker opened another request for it.
                return
            if not closure_processing_enabled():
                return
            if not closure.local_erasure_done:
                return
            if not closure.identity_erased_at:
                # Not waivable by ALLOW_ERASURE_WITHOUT_RECEIPTS: that hatch
                # is about owners this deployment cannot reach, whereas the
                # primary user row is always reachable — a surviving one
                # means the erasure did not run, not that it could not.
                logger.warning(
                    'GDPR closure has no erased primary identity, staying DELETING '
                    '[closure=%s correlation=%s]', closure.pk, closure.correlation_id,
                )
                return
            if not self._identity_still_erased(closure):
                return
            if already_certified:
                # Certified by a run that stopped before closing the account.
                self._close(closure, request.completed_at, request.completeness_waived)
                return

        registry = data_owner_report()
        if closure is not None:
            self._open_local_parts(request, registry)
        if self._sync_mirror_parts(request, registry):
            request.refresh_from_db()
            request.closure = closure
            if request.state == ErasureRequest.STATE_DELETED:
                return
        blockers = [*registry.problems, *mirrors.blockers(request, registry)]
        if not registry.owners_for(request.subject_type):
            # An erasure nobody was asked to perform must not report itself
            # complete; the inventory is what is wrong, and it says so here.
            blockers.append(
                f'no declared data owner claims subject_type={request.subject_type!r}'
            )
        unreceipted = request.unreceipted_owners
        if unreceipted:
            blockers.append(f'owners without an erasure receipt: {", ".join(unreceipted)}')

        waived = False
        if blockers:
            if request.state == ErasureRequest.STATE_TIMEOUT:
                # Already reported by the deadline sweep; re-driving it is
                # `gdpr_redrive_timeouts`, never a waiver taken on a receipt.
                return
            if not gdpr_settings.ALLOW_ERASURE_WITHOUT_RECEIPTS:
                # WAITING is not FAILING, and this line used to say it was.
                #
                # `_maybe_finalize` runs after EVERY receipt, so a healthy
                # multi-owner erasure passes through here once per owner that
                # has not answered yet. Logged at WARNING that made every
                # SUCCESSFUL erasure emit "not certifiable" — measured on a
                # client fleet 2026-09-15: the warning at 23:03:02.747, the
                # last receipt at .939, the request DELETED at .944. One
                # hundred and ninety-seven milliseconds, reported as a
                # compliance problem, on all thirty-four requests.
                #
                # An operator who sees that on every erasure stops reading it,
                # which is exactly when the one that is genuinely stuck
                # arrives. So the two cases are separated by the only thing
                # that distinguishes them — whether the receipts can still
                # come — rather than by hoping somebody checks the timestamps:
                #
                #   * only unreceipted owners, every part still inside its
                #     deadline  -> in flight, DEBUG;
                #   * anything the registry itself reports wrong, or a part
                #     past its deadline -> nobody is coming, WARNING.
                if self._still_in_flight(request, blockers, registry):
                    logger.debug(
                        'GDPR erasure %s awaiting receipts '
                        '[subject=%s:%s correlation=%s]: %s',
                        request.state, request.subject_type, request.subject_key,
                        request.correlation_id, '; '.join(blockers),
                    )
                    return
                logger.warning(
                    'GDPR erasure not certifiable, request stays %s '
                    '[subject=%s:%s correlation=%s]: %s',
                    request.state, request.subject_type, request.subject_key,
                    request.correlation_id, '; '.join(blockers),
                )
                return
            waived = True
            logger.error(
                'GDPR erasure marked DELETED without full receipts '
                '(ALLOW_ERASURE_WITHOUT_RECEIPTS is on) [subject=%s:%s correlation=%s]: %s',
                request.subject_type, request.subject_key, request.correlation_id,
                '; '.join(blockers),
            )

        if (closure is None and request.subject_type == SUBJECT_ACCOUNT
                and lifecycle.unerased_fields(request.subject_key, lock=True)):
            # Opened by a release that left the user row alone, or the row came
            # back since. Never erased from here: the account may be in use.
            logger.warning(
                'GDPR erasure not certifiable, request stays %s: the user row still '
                'identifies a person [subject=%s:%s correlation=%s]',
                request.state, request.subject_type, request.subject_key,
                request.correlation_id,
            )
            return

        completed_at = timezone.now()
        request.state               = ErasureRequest.STATE_DELETED
        request.completed_at        = completed_at
        request.completeness_waived = waived
        request.save(update_fields=['state', 'completed_at', 'completeness_waived'])

        # The processors' windows open the moment our own systems are clean:
        # an obligation recorded here is what `fully_erased_by` is computed
        # from, so the product can name both dates instead of one.
        from .subprocessors import record_subprocessor_obligations

        record_subprocessor_obligations(request)

        if closure is not None:
            self._close(closure, completed_at, waived)
        else:
            logger.info(
                'GDPR erasure completed [subject=%s:%s correlation=%s registry=%s waived=%s]',
                request.subject_type, request.subject_key, request.correlation_id,
                request.registry_version, waived,
            )

    @staticmethod
    def _identity_still_erased(closure: AccountClosureRequest) -> bool:
        """Measure the user row again before the closure is certified.

        Its identity was erased when the local work ended; the owners may have
        taken days since, and a restore or a sync can have written it back. Then
        it is erased again, unless the account is active: the worker marks that
        one stuck.
        """
        if not lifecycle.unerased_fields(closure.user_id, lock=True):
            return True
        if lifecycle.is_user_active(closure.user_id):
            logger.warning(
                'GDPR closure not certified: the user row identifies a person again and '
                'is active [closure=%s]', closure.pk,
            )
            return False
        try:
            with transaction.atomic():
                lifecycle.clear_unproven_placeholder(closure.user_id)
                lifecycle.erase_identity(closure.user_id)
                GDPROrchestrator._record_placeholder(closure)
        except Exception as e:
            logger.error(
                'GDPR primary identity erasure failed [closure=%s error=%s]',
                closure.pk, type(e).__name__,
            )
            return False
        return True

    @staticmethod
    def _record_placeholder(closure: AccountClosureRequest) -> None:
        """Remember what the erasure left on the row, in its transaction."""
        AccountClosureRequest.objects.filter(pk=closure.pk).update(
            identity_placeholder=lifecycle.placeholder_record(closure.user_id),
        )

    def _store_reregistration_hashes(self, user_id: UserId) -> None:
        """Persist salted hashes of the user's identifiers before erasure."""
        try:
            from django.contrib.auth import get_user_model

            from .reregistration import store_hashes
            user = get_user_model().objects.filter(pk=user_id).first()
            if user is None:
                return
            store_hashes(
                user_id,
                email=getattr(user, 'email', None),
                phone=getattr(user, 'phone', None),
            )
        except Exception as e:
            logger.error('Failed to store re-registration hashes: %s', type(e).__name__)

    def _publish_delete_requested(self, user_id: UserId, correlation_id: str, services: list[str]) -> None:
        try:
            from stapel_core.bus.event import Event
            from stapel_core.bus.router import get_bus
            get_bus().publish(GDPR_DELETE_REQUESTED, Event(
                event_type=GDPR_DELETE_REQUESTED,
                service='gdpr',
                payload={
                    'correlation_id': correlation_id,
                    'user_id': str(user_id),
                    'services': services,
                },
                key=str(user_id),
            ))
            logger.info('GDPR deletion dispatched [user_id=%s correlation=%s services=%s]',
                        user_id, correlation_id, services)
        except Exception as e:
            logger.error('Failed to publish GDPR delete event: %s', e)
            raise

    @staticmethod
    def _providers_to_run(closure: AccountClosureRequest, erasure: ErasureRequest) -> list:
        """Local providers this attempt still has to run.

        A provider that already ran to the end has a local receipt and is not
        run again. One without (it failed, the run died, or its owner is
        confirmed over comm or not declared) is repeated, which the provider
        contract requires to be safe. None runs once the identity is erased:
        it would look its rows up by an e-mail that no longer exists.
        """
        if closure.identity_erased_at is not None:
            return []
        receipted = set(erasure.parts.filter(
            state=ErasurePart.STATE_DONE, receipt_id__startswith=LOCAL_RECEIPT_PREFIX,
        ).values_list('owner', flat=True))
        return [p for p in gdpr_registry.providers if p.section not in receipted]

    def _run_deletion_inprocess(self, closure: AccountClosureRequest, erasure: ErasureRequest,
                                registry, claim: _Claim) -> dict[str, str]:
        """Run the outstanding local providers; return ``{section: exception class}``.

        Exception messages are not logged: a provider's error text can quote
        the row it was erasing.
        """
        failed: dict[str, str] = {}
        providers = self._providers_to_run(closure, erasure)
        for provider in providers:
            self._renew_claim(closure, claim)
            try:
                provider.anonymize(closure.user_id)
            except Exception as e:
                failed[provider.section] = type(e).__name__
        for provider in providers:
            self._renew_claim(closure, claim)
            try:
                provider.delete(closure.user_id)
            except Exception as e:
                failed.setdefault(provider.section, type(e).__name__)
                continue
            if provider.section not in failed:
                self._record_local_receipt(erasure, registry, provider.section)
        return failed

    def sweep_deletion_deadlines(self) -> int:
        """Mark overdue erasure parts TIMED OUT. Returns how many.

        A silent owner is not a finished owner: the part flips to TIMEOUT,
        which keeps blocking DELETED — and the request it belongs to flips
        too, with a ``gdpr.erasure.timeout`` action, so a host can alert.
        Silence used to die in a log line nobody read.
        """
        from stapel_core.comm import mutate_and_emit

        self._retry_answered_account_erasures()
        overdue = ErasurePart.objects.filter(
            state=ErasurePart.STATE_PENDING,
            deadline__lte=timezone.now(),
        )
        affected = list(overdue.values_list('request_id', 'owner'))
        count = overdue.update(
            state=ErasurePart.STATE_TIMEOUT,
            note='owner did not confirm erasure before its deadline',
        )
        if not count:
            return 0

        for request_id, owner in affected:
            logger.error('GDPR erasure part timed out [request=%s owner=%s]', request_id, owner)

        for request in ErasureRequest.objects.filter(
            pk__in={request_id for request_id, _ in affected},
        ).exclude(state__in=[ErasureRequest.STATE_DELETED, ErasureRequest.STATE_TIMEOUT]):
            silent = sorted(
                owner for request_id, owner in affected if request_id == request.pk
            )
            with mutate_and_emit() as emit:
                request.state = ErasureRequest.STATE_TIMEOUT
                request.save(update_fields=['state'])
                emit(
                    'gdpr.erasure.timeout',
                    {
                        'request_id': request.pk,
                        'correlation_id': request.correlation_id,
                        'subject_type': request.subject_type,
                        'subject_key': request.subject_key,
                        'owners': silent,
                        'due_at': request.due_at.isoformat(),
                    },
                    key=request.correlation_id,
                )
        return count

    def _retry_answered_account_erasures(self) -> None:
        """Try again to certify account erasures that have no closure and no
        open part: the worker retries closures only, and the inventory that
        held these back may have been corrected since."""
        open_parts = ErasurePart.objects.filter(request=OuterRef('pk')).exclude(
            state=ErasurePart.STATE_DONE,
        )
        for request in ErasureRequest.objects.filter(
            ~Exists(open_parts),
            state__in=[ErasureRequest.STATE_ERASING, ErasureRequest.STATE_TIMEOUT],
            subject_type=SUBJECT_ACCOUNT, closure__isnull=True,
        ):
            self._maybe_finalize(request)

    def plan_redrive(self, request: ErasureRequest) -> 'RedrivePlan':
        """What re-driving one TIMEOUT request would do. Dry-run and apply
        both count with this, so the two can never disagree."""
        parts = list(request.parts.all())
        unanswered = [p for p in parts if p.unanswered]
        closure = request.closure
        local_retry = bool(
            closure is not None
            and closure.status == AccountClosureRequest.STATUS_DELETING
            and not (closure.local_erasure_done and closure.identity_erased_at)
        )
        registry = data_owner_report()
        undeclared = [p.owner for p in unanswered if registry.owner(p.owner) is None]
        return RedrivePlan(
            request_id=request.pk,
            unanswered=[p.owner for p in unanswered],
            failed=[p.owner for p in parts if p.state == ErasurePart.STATE_FAILED],
            undeclared=undeclared,
            local_retry=local_retry,
            blocked=self._redrive_blocker(request, registry),
        )

    def _redrive_blocker(self, request: ErasureRequest, registry) -> str:
        closure = request.closure
        if closure is None:
            return ''
        if closure.status == AccountClosureRequest.STATUS_CANCELLED:
            # 0.9.6 could cancel a closure whose erasure was already announced;
            # asking again would erase an open account.
            return 'closure_cancelled'
        if closure.status != AccountClosureRequest.STATUS_DELETING:
            return ''
        if LegalHold.is_held(closure.user_id):
            return 'legal_hold'
        if lifecycle.is_user_active(closure.user_id):
            return CODE_USER_ACTIVE
        if closure.cancelled_at is not None:
            return CODE_CANCELLED
        if closure.identity_erased_at is not None:
            return self._late_owner_code(self._unreceipted_local_owners(request, registry))
        return ''

    def redrive_timed_out(self, request_id: int) -> 'RedrivePlan | None':
        """Re-open one TIMEOUT erasure and ask its silent owners again.

        Unanswered parts (PENDING or TIMEOUT) go back to PENDING with a fresh
        deadline, the request goes back to ERASING, and the original
        ``gdpr.erasure.requested`` is emitted again under the SAME
        correlation id — owners are idempotent and mint the same receipt id,
        so a re-drive can never produce a second record of one deletion.
        Receipts already collected stay. A closure whose local work never
        completed is re-entered through :meth:`execute_deletion`. One whose
        local work is done has ``user.deleted`` repeated too, for owners that
        listen to nothing else.

        Returns None when the request is no longer TIMEOUT (another run got
        there first, or a late receipt finalized it): that is what makes the
        command idempotent. A plan with ``blocked`` set was not carried out;
        the closure is marked stuck with that code, unless it is held or cancelled.

        Raises ``ValueError('closure_processing_disabled')`` while
        ``ACCOUNT_CLOSURE_PROCESSING_ENABLED`` is off.
        """
        if not closure_processing_enabled():
            raise ValueError('closure_processing_disabled')
        current = ErasureRequest.objects.filter(
            pk=request_id, state=ErasureRequest.STATE_TIMEOUT,
        ).select_related('closure').first()
        if current is None:
            return None
        plan = self.plan_redrive(current)
        if plan.blocked:
            if plan.blocked not in ('legal_hold', 'closure_cancelled'):
                self._mark_stuck(current.closure, plan.blocked)
            return plan
        reopened = self._reopen_timed_out(request_id, repeat_user_deleted=True)
        if reopened is None:
            return None
        request, plan = reopened
        closure = request.closure
        if closure is not None:
            self._reset_retry_budget(closure.pk)
        request.refresh_from_db()
        if plan.local_retry:
            closure.refresh_from_db()
            self.execute_deletion(closure)
        else:
            self._maybe_finalize(request)
        return plan

    def _reopen_timed_out(
        self, request_id: int, *, repeat_user_deleted: bool = False,
    ) -> 'tuple[ErasureRequest, RedrivePlan] | None':
        """The write half of a re-drive: reset the silent parts and ask again.

        ``gdpr.erasure.requested`` goes out again. ``user.deleted`` is emitted
        once automatically, by the run that finished the local work, and
        repeated only for ``gdpr_redrive_timeouts`` (*repeat_user_deleted*).
        """
        from stapel_core.comm import mutate_and_emit

        registry = data_owner_report()
        default_timeout = timedelta(hours=float(gdpr_settings.OWNER_TIMEOUT_HOURS or 24))
        now = timezone.now()

        with transaction.atomic():
            request = (
                ErasureRequest.objects.select_for_update()
                .filter(pk=request_id, state=ErasureRequest.STATE_TIMEOUT)
                .first()
            )
            if request is None:
                return None
            plan = self.plan_redrive(request)
            with mutate_and_emit() as emit:
                for part in request.parts.filter(
                    state__in=[ErasurePart.STATE_PENDING, ErasurePart.STATE_TIMEOUT],
                ):
                    owner = registry.owner(part.owner)
                    part.state = ErasurePart.STATE_PENDING
                    part.deadline = now + (owner.timeout if owner else default_timeout)
                    part.note = f're-driven {now.isoformat()} after a timeout'
                    part.save(update_fields=['state', 'deadline', 'note'])
                request.state = ErasureRequest.STATE_ERASING
                request.save(update_fields=['state'])
                if plan.unanswered:
                    self._emit_erasure_requested(emit, request)
                    closure = request.closure
                    if (repeat_user_deleted and closure is not None
                            and closure.local_erasure_done):
                        emit(
                            'user.deleted',
                            {
                                'user_id': str(closure.user_id),
                                'correlation_id': request.correlation_id,
                                'trigger': closure.trigger,
                            },
                            key=str(closure.user_id),
                        )

        logger.info(
            'GDPR erasure re-driven [request=%s correlation=%s owners=%s]',
            request.pk, request.correlation_id, plan.unanswered,
        )
        return request, plan

    # -------------------------------------------------------------------------
    # Owner liveness
    # -------------------------------------------------------------------------

    def probe_data_owners(self) -> str:
        """Ask every declared owner to prove its erasure path is consumed.

        Returns the probe's correlation id. Owners answer
        ``gdpr.owner.alive`` from the *same* subscriber that handles
        erasure, so an answer is evidence the consumer runs — not that a
        container is deployed.
        """
        from stapel_core.comm import mutate_and_emit

        from .models import DataOwnerHealth

        registry = data_owner_report()
        correlation_id = str(uuid_lib.uuid4())
        now = timezone.now()

        with mutate_and_emit() as emit:
            for owner in registry.owners:
                DataOwnerHealth.objects.update_or_create(
                    owner=owner.name,
                    defaults={
                        'last_probe_at': now,
                        'declared_subject_types': list(owner.subjects),
                    },
                )
            emit(
                'gdpr.owner.probe',
                {'correlation_id': correlation_id},
                key=correlation_id,
            )
        logger.info('GDPR owner probe sent [correlation=%s owners=%s]',
                    correlation_id, list(registry.names))
        return correlation_id

    def record_owner_alive(self, owner: str, subject_types_answered: list[str],
                           *, sender: str = '') -> None:
        """Store an owner's ``gdpr.owner.alive`` answer.

        A mirror that answers under a shared name is stored under its own,
        when *sender* tells which service it is.
        """
        registry = data_owner_report()
        if mirrors.is_mirror(owner) and mirrors.is_shared(owner):
            service = mirrors.sender_of(owner, sender)
            own_name = mirrors.owner_label(service)
            if service and own_name != owner:
                self._stamp_alive(own_name, subject_types_answered, registry)
                if registry.owner(owner) is None:
                    return
        self._stamp_alive(owner, subject_types_answered, registry)

    @staticmethod
    def _stamp_alive(owner: str, subject_types_answered: list[str], registry) -> None:
        from .models import DataOwnerHealth

        owner = owner[:128]
        now = timezone.now()
        declared = registry.owner(owner)
        answered = DataOwnerHealth.objects.filter(last_alive_at__isnull=False)
        earlier = answered.filter(owner=owner).exists()
        if not earlier and mirrors.is_mirror(owner):
            # It may have answered under a shared name before.
            earlier = any(map(mirrors.is_shared, answered.filter(
                owner__startswith=mirrors.OWNER_PREFIX,
            ).values_list('owner', flat=True)))
        DataOwnerHealth.objects.update_or_create(
            owner=owner,
            defaults={
                'last_alive_at': now,
                'registry_version': registry.version,
                **({} if earlier else {'first_alive_at': now}),
                'answered_subject_types': list(subject_types_answered or []),
                **(
                    {'declared_subject_types': list(declared.subjects)}
                    if declared is not None else {}
                ),
            },
        )


gdpr_orchestrator = GDPROrchestrator()
