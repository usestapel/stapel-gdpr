"""Re-arm the erasure clock for data a backup restore brought back.

A restore is the one operation that silently undoes a completed erasure: the
rows come back, the owners have long since confirmed, and the request says
DELETED. Nothing in the system notices, because nothing is watching the
database for resurrection — and it must not be, since that watcher would be
a second mechanism with its own failure modes.

So the runbook is one command, and it is the deploy README's one line:
*after any restore, run this with the backup's timestamp*. Every erasure
that completed inside the restored window (plus a day of slack, because a
backup's own clock and ours are never exactly the same) is cloned as
``origin="restore_requeue"`` and re-dispatched to its owners.

Idempotent by construction rather than by a flag file: the clone carries a
FK to the request it re-runs and ``(origin, source_request)`` is unique, so
a second run for the same — or an overlapping — window re-derives the same
pairs. A clone that completed inside the window is asked for once more, which
erases nothing twice.

**Accounts.** A restored user row names the person again and can log in. It is
closed anew without a grace period: deactivated, sessions revoked, every owner
asked, identity erased. A restore brings rows back active, so the command first
prints which of the accounts are active, with their ``last_login``, and goes on
only with ``--yes``. An old or empty ``last_login`` does not prove that nobody
uses the account: it is stamped on sign-in, not when a token is refreshed.

``--yes`` closes ALL the listed accounts for good. Among them can be a live one
that the restore did not bring back: a guest that was erased and signed up later
on the same row. Superusers get no extra protection.

Run it BEFORE the restored system serves traffic, and again until it exits 0.
Every run reads the user rows of all accounts erased since the backup, whether
or not it re-queued anything for them.

**The records themselves.** The command knows only the erasures on record here.
When this service's own tables came from the same backup, the later ones are
gone. It cannot tell that from "there were none", so it refuses when none is on
record after ``--restored-from``; ``--confirm-no-later-erasures`` says that there
were none. An erasure that completed after the restore hides the loss.

Exit codes: 0 — no account erased since the backup is on file; 1 — at least one
is, also in a ``--dry-run``; 2 — refused, nothing was written.
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from datetime import timedelta

from stapel_gdpr import lifecycle
from stapel_gdpr.errors import SessionRevocationUnavailable
from stapel_gdpr.models import AccountClosureRequest, ErasureRequest
from stapel_gdpr.orchestrator import gdpr_orchestrator
from stapel_gdpr.owners import SUBJECT_ACCOUNT

#: How far before the restore point to look. A backup's timestamp is the
#: moment the snapshot started, not the moment every table in it was
#: consistent, so an erasure that completed just before it may still be in
#: the restored data.
SLACK = timedelta(days=1)

EXIT_REFUSED = 2
CHUNK = 500


class Command(BaseCommand):
    help = (
        "Re-queue erasures whose data a backup restore may have brought back. "
        "Idempotent: safe to re-run for the same or an overlapping window. Exit "
        "codes: 0 no account erased since the backup is on file; 1 at least one "
        "is; 2 refused, nothing was written."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--restored-from",
            required=True,
            help="ISO datetime of the backup that was restored (e.g. 2026-08-01T03:00:00Z).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would be re-queued and write nothing.",
        )
        parser.add_argument(
            "--yes",
            action="store_true",
            help="Close ALL the listed accounts although they are active, for good. "
                 "That includes a guest that was erased and signed up later on the "
                 "same row, and superusers: look at the list first.",
        )
        parser.add_argument(
            "--confirm-no-later-erasures",
            action="store_true",
            help="State that no erasure completed after the backup. Needed when "
                 "none is on record: they may have been lost in the same restore.",
        )

    def handle(self, *args, **options):
        raw = options["restored_from"]
        restored_from = parse_datetime(raw)
        if restored_from is None:
            raise CommandError(
                f"--restored-from {raw!r} is not an ISO datetime "
                "(e.g. 2026-08-01T03:00:00Z)",
                returncode=EXIT_REFUSED,
            )
        if timezone.is_naive(restored_from):
            restored_from = timezone.make_aware(restored_from)

        cutoff = restored_from - SLACK
        # Only completed erasures can have been undone: an open one is still
        # being worked and its owners will erase the restored rows anyway.
        completed = ErasureRequest.objects.filter(
            state=ErasureRequest.STATE_DELETED, completed_at__gte=cutoff,
        )
        if not options["confirm_no_later_erasures"] and not completed.filter(
            completed_at__gte=restored_from,
        ).exclude(origin=ErasureRequest.ORIGIN_RESTORE_REQUEUE).exists():
            raise CommandError(
                f"no erasure is on record as completed after {restored_from.isoformat()}. "
                "Either there was none, or this service's own tables were restored from "
                "the same backup and the records are lost: then only a list of erased ids "
                "kept outside this database can tell which accounts to erase again. If "
                "there was none, pass --confirm-no-later-erasures. Nothing was written.",
                returncode=EXIT_REFUSED,
            )

        candidates = self._candidates(completed, cutoff)
        self._announce_active(candidates, options)

        requeued = skipped = 0
        for source in candidates:
            if options["dry_run"]:
                self.stdout.write(
                    f"would re-queue {source.subject_type}:{source.subject_key} "
                    f"(request {source.pk}, completed {source.completed_at.isoformat()})"
                )
                requeued += 1
                continue
            try:
                clone = gdpr_orchestrator.request_erasure(
                    source.subject_type,
                    source.subject_key,
                    workspace_id=source.workspace_id,
                    requested_by=source.requested_by,
                    origin=ErasureRequest.ORIGIN_RESTORE_REQUEUE,
                    source_request=source,
                    restored_from=restored_from,
                    note=f"re-queued after restore from {restored_from.isoformat()}",
                    close_active_account=options["yes"],
                )
            except IntegrityError:
                # The unique (origin, source_request) pair lost a race with a
                # concurrent run. That is the mechanism working, not an error.
                skipped += 1
                continue
            except (ValueError, SessionRevocationUnavailable) as e:
                # A subject type that has since left SUBJECT_TYPES, a legal
                # hold, an open closure: report it rather than skipping quietly
                # — the data is back.
                self.stderr.write(
                    f"cannot re-queue request {source.pk} "
                    f"({source.subject_type}:{source.subject_key}): {e}"
                )
                skipped += 1
                continue
            requeued += 1
            self.stdout.write(
                f"re-queued {source.subject_type}:{source.subject_key} "
                f"as request {clone.pk}"
            )

        verb = "would re-queue" if options["dry_run"] else "re-queued"
        self.stdout.write(
            self.style.SUCCESS(
                f"{verb} {requeued} erasure(s) completed since "
                f"{cutoff.isoformat()}; {skipped} skipped."
            )
        )
        on_file, unproven = self._measure(completed)
        if on_file or unproven:
            raise CommandError(
                f"{len(on_file)} account(s) still identify a person"
                + (f", erased as request(s) {', '.join(map(str, on_file))}" if on_file else "")
                + (f"; {len(unproven)} cannot be judged, request(s) "
                   f"{', '.join(map(str, unproven))}" if unproven else "")
                + ". See `gdpr_stuck_erasures --pending`; do not serve traffic before they "
                "are erased, held or cleared by hand."
            )

    @staticmethod
    def _candidates(completed, cutoff) -> list:
        """What to ask for again: not re-queued yet for this or an earlier restore."""
        again = {"requeues__origin": ErasureRequest.ORIGIN_RESTORE_REQUEUE}
        # A re-queue made while the user row was still gone opened no closure.
        # The row may have come back since, and that request will not erase it.
        before_the_row = ErasureRequest.objects.filter(
            subject_type=SUBJECT_ACCOUNT, origin=ErasureRequest.ORIGIN_RESTORE_REQUEUE,
            closure__isnull=True, source_request__completed_at__gte=cutoff,
        ).exclude(state=ErasureRequest.STATE_DELETED).exclude(**again)
        return sorted(
            [*completed.exclude(**again),
             *(r for r in before_the_row if lifecycle.is_user_on_file(r.subject_key))],
            key=lambda request: request.pk,
        )

    def _announce_active(self, candidates, options) -> None:
        """Say which accounts are in use, as far as the rows can tell."""
        keys = {r.subject_key: r for r in candidates if r.subject_type == SUBJECT_ACCOUNT}
        closing = set(map(str, AccountClosureRequest.objects.filter(status__in=[
            AccountClosureRequest.STATUS_GRACE, AccountClosureRequest.STATUS_DELETING,
        ]).values_list("user_id", flat=True)))
        accounts = active = 0
        for key, user, fields in self._rows(sorted(keys)):
            if not fields or str(user.pk) in closing:
                continue
            accounts += 1
            if user.is_active:
                active += 1
                self.stdout.write(f"request={keys[key].pk} account={key} {lifecycle.activity(user)}")
        if not accounts:
            return
        self.stdout.write(
            f"accounts on file to close: {accounts}, active: {active}. An old or empty "
            "last_login does not prove that an account is unused."
        )
        if active and not options["yes"] and not options["dry_run"]:
            raise CommandError(
                f"{active} account(s) are active and would be closed for good. Look at "
                "them, then pass --yes. Nothing was written.",
                returncode=EXIT_REFUSED,
            )

    def _measure(self, completed) -> tuple[list, list]:
        """Newest request of every account erased since the cutoff whose row is
        on file, and of those whose row cannot be judged."""
        newest = dict(completed.filter(
            subject_type=SUBJECT_ACCOUNT,
        ).order_by("pk").values_list("subject_key", "pk"))
        on_file, unproven = [], []
        for key, user, fields in self._rows(sorted(newest)):
            if fields:
                judged = lifecycle.identity_left(user)
                (on_file if judged else unproven).append(newest[key])
        return sorted(on_file), sorted(unproven)

    @staticmethod
    def _rows(keys):
        """``(subject key, user row, fields not erased)`` for those with a row."""
        for start in range(0, len(keys), CHUNK):
            users = lifecycle.users_by_key(keys[start:start + CHUNK])
            recorded = lifecycle.recorded_placeholders(user.pk for user in users.values())
            for key, user in users.items():
                yield key, user, lifecycle.not_erased(user, recorded)
