"""List account erasures whose user row still identifies a person.

    python manage.py gdpr_audit_account_identity
    python manage.py gdpr_audit_account_identity --ids-only
    python manage.py gdpr_audit_account_identity --json

Reads only. Up to 0.10.1 an account erasure opened without a closure
(``POST /erasures``, ``request_erasure("account", ...)``, the re-queue after a
restore) erased what the data owners hold, left the user row as it was and
reported ``deleted``. Each line names the newest erasure of such an account:

    request=17 account=<user id> state=deleted completed=2026-01-02T03:04:05+00:00 fields=email,username active=yes last_login=2026-02-01T10:00:00+00:00

``fields`` are names, never values. ``active=yes`` with a later ``last_login``
means that somebody uses the account. An old or empty ``last_login`` does not
mean that nobody does: it is stamped on sign-in, not when a token is refreshed.

An erasure without a closure that is still open is listed too (``state=erasing``
or ``timeout``): it cannot complete while the row is there. An account with an
open closure is only counted: the closure erases it.

At most ``--limit`` erasures are listed (default 1000, ``0`` for all); the
counts always cover everything. Only the user table of THIS service is read.

Accounts erased by a host's own ``PRIMARY_IDENTITY_ERASURE`` before 0.10.2 whose
rows cannot be judged are counted, not listed. A guest whose identity fields are
all empty is not a person here. One that was erased as a guest and signed up on
the same row LATER is listed like a false report; the two cannot be told apart.

Exit codes: 0 — nothing is listed; 3 — at least one is.
"""
import json

from django.core.management.base import BaseCommand
from django.db.models import Q

from stapel_gdpr import lifecycle
from stapel_gdpr.models import AccountClosureRequest, ErasureRequest
from stapel_gdpr.owners import SUBJECT_ACCOUNT

EXIT_FOUND = 3
CHUNK = 500


class Command(BaseCommand):
    help = (
        'Read-only: list account erasures whose user row still holds an e-mail, '
        'phone or user name. Exit codes: 0 nothing is listed; 3 at least one is.'
    )

    def add_arguments(self, parser):
        output = parser.add_mutually_exclusive_group()
        output.add_argument(
            '--ids-only', action='store_true',
            help='Print the ids of the listed requests alone, one per line.',
        )
        output.add_argument(
            '--json', action='store_true', help='Print one JSON object.',
        )
        parser.add_argument(
            '--limit', type=int, default=1000,
            help='List at most N erasures (default 1000, 0 for all).',
        )

    def handle(self, *args, **options):
        limit = max(options['limit'], 0)
        checked = found = closing = unproven = last = 0
        listed = []
        erasures = ErasureRequest.objects.filter(subject_type=SUBJECT_ACCOUNT)
        judged = erasures.filter(
            Q(state=ErasureRequest.STATE_DELETED) | Q(closure__isnull=True),
        ).order_by('pk')
        while chunk := list(judged.filter(pk__gt=last)[:CHUNK]):
            last = chunk[-1].pk
            keys = {request.subject_key for request in chunk}
            newest: dict = {}
            for key, pk in erasures.filter(subject_key__in=keys).order_by('pk').values_list(
                'subject_key', 'pk',
            ):
                newest[key] = pk
            users = lifecycle.users_by_key(keys)
            recorded = lifecycle.recorded_placeholders(user.pk for user in users.values())
            pending = {pk for pk in AccountClosureRequest.objects.filter(
                user_id__in=[user.pk for user in users.values()], status__in=[
                    AccountClosureRequest.STATUS_GRACE, AccountClosureRequest.STATUS_DELETING,
                ],
            ).values_list('user_id', flat=True)}
            for request in chunk:
                if newest[request.subject_key] != request.pk:
                    continue  # the newest erasure of an account speaks for it
                checked += 1
                user = users.get(request.subject_key)
                if user is None:
                    continue
                fields = lifecycle.identity_left(user, recorded)
                if not fields:
                    unproven += bool(lifecycle.identity_unproven(user, recorded))
                    continue
                if user.pk in pending:
                    closing += 1
                    continue
                found += 1
                if not limit or len(listed) < limit:
                    listed.append(self._entry(request, user, fields))

        truncated = found - len(listed)
        if options['json']:
            self.stdout.write(json.dumps({
                'checked': checked, 'found': found, 'closure_open': closing,
                'unproven': unproven,
                'truncated': truncated, 'erasures': listed,
            }))
        else:
            for entry in listed:
                self.stdout.write(
                    str(entry['request']) if options['ids_only'] else self._line(entry)
                )
            notes = self.stderr if options['ids_only'] else self.stdout
            notes.write(
                f'accounts checked: {checked}; still identify a person: {found}'
                + (f' ({truncated} not listed, raise --limit)' if truncated else '')
                + f'; left to an open closure: {closing}'
            )
            if unproven:
                notes.write(
                    f'cannot be judged: {unproven} (erased by a PRIMARY_IDENTITY_ERASURE '
                    'callable before 0.10.2 recorded what it leaves)'
                )
            if not checked:
                notes.write(
                    "no account erasure is on record. If this service's own tables were "
                    'restored from a backup, that says nothing about the accounts.'
                )
        if found:
            raise SystemExit(EXIT_FOUND)

    @staticmethod
    def _entry(request, user, fields) -> dict:
        last_login = getattr(user, 'last_login', None)
        return {
            'request': request.pk,
            'closure': request.closure_id,
            'account': request.subject_key,
            'state': request.state,
            'completed_at': request.completed_at.isoformat() if request.completed_at else None,
            'fields': fields,
            'active': bool(user.is_active),
            'last_login': last_login.isoformat() if last_login else None,
        }

    @staticmethod
    def _line(entry) -> str:
        return (
            f"request={entry['request']} account={entry['account']} state={entry['state']} "
            f"completed={entry['completed_at'] or '-'} fields={','.join(entry['fields'])} "
            f"active={'yes' if entry['active'] else 'no'} last_login={entry['last_login'] or '-'}"
        )
