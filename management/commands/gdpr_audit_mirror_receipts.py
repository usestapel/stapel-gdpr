"""List completed account erasures that a copy of the user row may have survived.

    python manage.py gdpr_audit_mirror_receipts
    python manage.py gdpr_audit_mirror_receipts --ids-only

Reads only; nothing is re-driven and no stored outcome changes. Up to 0.10.0 an
erasure completed without a service that keeps identity copies when that
service was not a declared data owner, and on the first receipt when several
services shared one owner name. Each line names a completed request and the
services that have not confirmed that account in any completed request:

    request=17 closure=9 completed=2026-01-02T03:04:05+00:00 missing=chat,profiles

``missing=unknown`` means that the part was closed under a shared name and
nothing says which services stand behind it: declare them first.

The services compared are those known NOW: the ``identity_mirror:<service>``
owners in ``DATA_OWNERS``, ``IDENTITY_MIRRORS``, and mirrors that recently
answered the probe. One that joined the fleet after an erasure is listed for it
too. One that is known nowhere is not listed: run this after correcting the
inventory. An account erased again successfully is no longer listed.

Exit codes: 0 — nothing found; 3 — requests are listed.
"""
from collections import defaultdict

from django.core.management.base import BaseCommand

from stapel_gdpr import mirrors
from stapel_gdpr.models import ErasurePart, ErasureRequest, MirrorReceipt
from stapel_gdpr.owners import SUBJECT_ACCOUNT, data_owner_report

EXIT_FOUND = 3
CHUNK = 500


class Command(BaseCommand):
    help = (
        'Read-only: list completed account erasures without a receipt from '
        'every service that keeps identity copies. Exit 0: none; 3: listed.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--ids-only', action='store_true',
            help='Print the request ids alone, one per line.',
        )

    def handle(self, *args, **options):
        registry = data_owner_report()
        known = (
            mirrors.covered_services(registry) | mirrors.undeclared_mirrors(registry)
        ) - {''}
        ids_only = options['ids_only']
        if not ids_only:
            self.stdout.write(
                'services known to keep identity copies: '
                + (', '.join(sorted(known)) or 'none declared')
            )

        completed = ErasureRequest.objects.filter(
            subject_type=SUBJECT_ACCOUNT, state=ErasureRequest.STATE_DELETED,
        ).order_by('pk')
        checked = found = last = 0
        while chunk := list(completed.filter(pk__gt=last)[:CHUNK]):
            last = chunk[-1].pk
            confirmed, shared, latest = self._evidence(completed, chunk, registry)
            for request in chunk:
                if latest[request.subject_key] != request.pk:
                    continue  # the newest erasure of an account speaks for it
                checked += 1
                missing = sorted(known - confirmed[request.subject_key])
                if not missing and request.pk not in shared:
                    continue
                found += 1
                if ids_only:
                    self.stdout.write(str(request.pk))
                    continue
                at = request.completed_at
                self.stdout.write(
                    f'request={request.pk} closure={request.closure_id or "-"} '
                    f'completed={at.isoformat() if at else "-"} '
                    f'missing={",".join(missing) or "unknown"}'
                )
        if not ids_only:
            self.stdout.write(f'accounts checked: {checked}; incomplete: {found}')
        if found:
            raise SystemExit(EXIT_FOUND)

    @staticmethod
    def _evidence(completed, chunk, registry):
        """Per account: confirmed services and newest request. And the requests
        closed under a shared name whose services are not known."""
        siblings = dict(completed.filter(
            subject_key__in={r.subject_key for r in chunk},
        ).values_list('pk', 'subject_key'))
        latest: dict = {}
        for pk, subject in sorted(siblings.items()):
            latest[subject] = pk
        confirmed, shared = defaultdict(set), set()
        for pk, owner in ErasurePart.objects.filter(
            request__in=siblings, state=ErasurePart.STATE_DONE,
            owner__startswith=mirrors.OWNER_PREFIX,
        ).values_list('request_id', 'owner'):
            if not mirrors.is_mirror(owner):
                continue
            if mirrors.is_shared(owner):
                if not mirrors.awaited_services(owner, registry):
                    shared.add(pk)
            else:
                confirmed[siblings[pk]].add(mirrors.service_in(owner))
        for pk, service in MirrorReceipt.objects.filter(
            request__in=siblings,
        ).exclude(service='').values_list('request_id', 'service'):
            confirmed[siblings[pk]].add(service)
        return confirmed, shared, latest
