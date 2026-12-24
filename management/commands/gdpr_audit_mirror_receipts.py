"""List completed account erasures that a copy of the user row may have survived.

    python manage.py gdpr_audit_mirror_receipts
    python manage.py gdpr_audit_mirror_receipts --ids-only
    python manage.py gdpr_audit_mirror_receipts --include-before-arrival

Reads only; nothing is re-driven and no stored outcome changes. Up to 0.10.0 an
erasure completed without a service that keeps identity copies when that
service was not a declared data owner, and on the first receipt when several
services shared one owner name. Each line names a completed request and the
services that have not confirmed that account in any completed request:

    request=17 closure=9 completed=2026-01-02T03:04:05+00:00 active=no last_login=- missing=chat,profiles

``active`` and ``last_login`` are those of the user row now (absent without one).
A re-drive refuses an active account that still names a person; look at it
first. An old or empty ``last_login`` does not prove that nobody uses it: it is
stamped on sign-in, not when a token is refreshed.

``missing=unknown`` means that the part was closed under a shared name and
nothing says which services stand behind it: declare them first.

The services compared are those known NOW: the ``identity_mirror:<service>``
owners in ``DATA_OWNERS``, ``IDENTITY_MIRRORS``, and mirrors that recently
answered the probe. One that is known nowhere is not listed: run this after
correcting the inventory. An account erased again successfully is no longer
listed.

When a service became known decides where a request goes:

* main list — the service was known here when the erasure completed, or the
  erasure was closed under a name that several services shared;
* arrival unknown — nothing says since when the service has kept copies. That is
  so for every owner that already answered the probe before this release, and
  for one that has not answered it yet. Listed in a section of its own;
* before arrival — the service first answered here after the erasure completed.
  Only counted; ``--include-before-arrival`` lists them. A service that mirrored
  users for a while WITHOUT answering looks the same: list them if that is
  possible.

``--ids-only`` prints the ids of the main list, then of the second section, and
the counts on stderr.

Exit codes: 0 — nothing is listed; 3 — the main list has entries; 4 — only the
section with an unknown arrival has. Erasures before an arrival do not count.
"""
from collections import defaultdict

from django.core.management.base import BaseCommand
from django.db.models import F, Min, Q

from stapel_gdpr import lifecycle, mirrors
from stapel_gdpr.models import DataOwnerHealth, ErasurePart, ErasureRequest, MirrorReceipt
from stapel_gdpr.owners import SUBJECT_ACCOUNT, data_owner_report

EXIT_FOUND = 3
EXIT_ARRIVAL_UNKNOWN = 4
CHUNK = 500


class Command(BaseCommand):
    help = (
        'Read-only: list completed account erasures without a receipt from '
        'every service that keeps identity copies. Erasures that completed '
        'before such a service first answered here are only counted; where that '
        'time is not known they are listed in a section of their own. Exit '
        'codes: 0 nothing is listed; 3 the main list has entries; 4 only the '
        'section with an unknown arrival has.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--ids-only', action='store_true',
            help='Print the ids of the listed requests alone, one per line.',
        )
        parser.add_argument(
            '--include-before-arrival', action='store_true',
            help='List erasures that completed before the missing service first '
                 'answered here too. Needed when a service may have kept copies '
                 'earlier without answering.',
        )

    def handle(self, *args, **options):
        registry = data_owner_report()
        known = (
            mirrors.covered_services(registry) | set(mirrors.undeclared_mirrors(registry))
        ) - {''}
        self.ids_only = options['ids_only']
        notes = self.stderr if self.ids_only else self.stdout
        if not self.ids_only:
            self.stdout.write(
                'services known to keep identity copies: '
                + (', '.join(sorted(known)) or 'none declared')
            )

        completed = ErasureRequest.objects.filter(
            subject_type=SUBJECT_ACCOUNT, state=ErasureRequest.STATE_DELETED,
        ).order_by('pk')
        self.seen, self.arrived = self._arrivals(known)
        checked = found = last = 0
        unknown, before = [], []
        before_count = 0
        while chunk := list(completed.filter(pk__gt=last)[:CHUNK]):
            last = chunk[-1].pk
            evidence = self._evidence(completed, chunk, registry)
            confirmed, shared, unproven, latest = evidence
            self.users = lifecycle.users_by_key({r.subject_key for r in chunk})
            for request in chunk:
                if latest[request.subject_key] != request.pk:
                    continue  # the newest erasure of an account speaks for it
                checked += 1
                missing = known - confirmed[request.subject_key]
                if request.pk in shared or missing and request.pk in unproven:
                    found += 1
                    self._line(request, missing)
                    continue
                present = {s for s in missing if self._known_by(s, request)}
                late = {s for s in missing - present if s in self.arrived}
                undated = missing - present - late
                if present:
                    found += 1
                    self._line(request, present | undated)
                elif undated:
                    unknown.append(self._format(request, undated))
                elif late:
                    before_count += 1
                    if options['include_before_arrival']:
                        before.append(self._format(request, late))
        if unknown and not self.ids_only:
            self.stdout.write(
                'not known whether the service kept copies when the erasure completed:'
            )
        for line in unknown:
            self.stdout.write(line)
        if before and not self.ids_only:
            self.stdout.write('completed before the service first answered here:')
        for line in before:
            self.stdout.write(line)
        notes.write(
            f'accounts checked: {checked}; incomplete: {found}; '
            f'arrival unknown: {len(unknown)}'
        )
        notes.write(
            f'completed before the missing service first answered here: {before_count}'
            + ('' if options['include_before_arrival'] or not before_count
               else ' (--include-before-arrival lists them)')
        )
        if found:
            raise SystemExit(EXIT_FOUND)
        if unknown:
            raise SystemExit(EXIT_ARRIVAL_UNKNOWN)

    def _format(self, request, missing) -> str:
        if self.ids_only:
            return str(request.pk)
        at = request.completed_at
        user = self.users.get(request.subject_key)
        return (
            f'request={request.pk} closure={request.closure_id or "-"} '
            f'completed={at.isoformat() if at else "-"} '
            f'{lifecycle.activity(user) + " " if user else ""}'
            f'missing={",".join(sorted(missing)) or "unknown"}'
        )

    def _line(self, request, missing) -> None:
        self.stdout.write(self._format(request, missing))

    def _known_by(self, service, request) -> bool:
        seen = self.seen.get(service)
        return seen is not None and (
            request.completed_at is None or seen <= request.completed_at
        )

    @staticmethod
    def _arrivals(known) -> tuple[dict, set]:
        """When each service was first seen here, and for which of them that is
        when it arrived: its first answer to the probe is on record."""
        seen, arrived = {}, set()

        def note(service, at):
            if service in known and at is not None:
                seen[service] = min(at, seen.get(service, at))

        for owner, first in DataOwnerHealth.objects.filter(
            owner__startswith=mirrors.OWNER_PREFIX, first_alive_at__isnull=False,
        ).values_list('owner', 'first_alive_at'):
            note(mirrors.service_in(owner), first)
            arrived.add(mirrors.service_in(owner))
        for service, first in MirrorReceipt.objects.order_by().values_list(
            'service',
        ).annotate(first=Min('received_at')):
            note(service, first)
        for owner, first in ErasurePart.objects.filter(
            owner__startswith=mirrors.OWNER_PREFIX,
        ).order_by().values_list('owner').annotate(first=Min('request__requested_at')):
            note(mirrors.service_in(owner), first)
        return seen, arrived

    @staticmethod
    def _evidence(completed, chunk, registry):
        """Per account: confirmed services and newest request. And the requests
        closed under a shared name: those whose services are not known, and those
        that completed without any sender on record."""
        siblings = dict(completed.filter(
            subject_key__in={r.subject_key for r in chunk},
        ).values_list('pk', 'subject_key'))
        latest: dict = {}
        for pk, subject in sorted(siblings.items()):
            latest[subject] = pk
        confirmed, shared, unproven = defaultdict(set), set(), set()
        for pk, owner in ErasurePart.objects.filter(
            request__in=siblings, state=ErasurePart.STATE_DONE,
            owner__startswith=mirrors.OWNER_PREFIX,
        ).values_list('request_id', 'owner'):
            if not mirrors.is_mirror(owner):
                continue
            if mirrors.is_shared(owner):
                unproven.add(pk)
                if not mirrors.awaited_services(owner, registry):
                    shared.add(pk)
            else:
                confirmed[siblings[pk]].add(mirrors.service_in(owner))
        for pk, service, in_time in MirrorReceipt.objects.filter(
            request__in=siblings,
        ).exclude(service='').values_list(
            'request_id', 'service', Q(received_at__lte=F('request__completed_at')),
        ):
            confirmed[siblings[pk]].add(service)
            if in_time:
                unproven.discard(pk)
        return confirmed, shared, unproven, latest
