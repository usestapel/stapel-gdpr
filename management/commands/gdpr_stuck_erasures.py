"""List account erasures the worker gave up on, and re-drive one.

    python manage.py gdpr_stuck_erasures                 # stuck only
    python manage.py gdpr_stuck_erasures --pending       # and everything in `deleting`
    python manage.py gdpr_stuck_erasures --redrive 42    # by closure id
    python manage.py gdpr_stuck_erasures --redrive 42 --erase-active-user

A re-drive starts one attempt now with a fresh attempt budget; providers that
already have a receipt are not run again. Rows are named by closure id only.

``user=active`` marks a closure whose account was reactivated, ``cancelled=yes``
one that was cancelled and then set back to ``deleting`` by a 0.9.6 worker. The
worker erases neither: they become stuck. ``status=grace`` means that the erasure
had not begun, so the closure can still be cancelled. ``--redrive`` refuses all
three, unless ``--erase-active-user`` says that the account is to be erased
anyway; an active one is then deactivated and its sessions are revoked first.

While ``ACCOUNT_CLOSURE_PROCESSING_ENABLED`` is off the listing says so and a re-drive
is refused. That is the value this command read; a running worker keeps the one
it started with (gauge ``gdpr_account_closure_processing_enabled``).

``reported erased, issuer not confirmed: N`` counts accounts erased in a project
that is not known to hold the issuer's user table (``gdpr.E021``). The user row
there may still exist. It does not change the exit code.

Exit codes:

* 0 — nothing is stuck; or the re-driven erasure completed or now waits for
  its remote owners' receipts;
* 1 — the re-drive was refused: unknown closure, not being erased, processing
  switched off, under a legal hold, its user is active, it was cancelled, its
  sessions cannot be revoked, or another run owns it (also any unexpected error);
* 2 — bad command line;
* 3 — stuck erasures exist; or the re-driven attempt failed again.
"""
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from stapel_gdpr.errors import SessionRevocationUnavailable
from stapel_gdpr.lifecycle import is_user_active, issuer_confirmed
from stapel_gdpr.metrics import refresh_erasure_gauges
from stapel_gdpr.models import AccountClosureRequest, ErasureRequest
from stapel_gdpr.orchestrator import closure_processing_enabled, gdpr_orchestrator

EXIT_UNFINISHED = 3


class Command(BaseCommand):
    help = (
        'List account erasures that exhausted their attempts, or re-drive one. '
        'Exit 0: nothing stuck / re-drive accepted; 1: re-drive refused; '
        '3: stuck erasures exist / re-drive failed again.'
    )

    def add_arguments(self, parser):
        group = parser.add_mutually_exclusive_group()
        group.add_argument(
            '--redrive', type=int, metavar='CLOSURE_ID',
            help='Run this closure now with a fresh attempt budget.',
        )
        group.add_argument(
            '--pending', action='store_true',
            help='Also list erasures still being retried or awaiting receipts.',
        )
        parser.add_argument(
            '--erase-active-user', action='store_true',
            help='With --redrive: erase the account although it is active again '
                 'or its closure was cancelled.',
        )

    def handle(self, *args, **options):
        if options['erase_active_user'] and options['redrive'] is None:
            raise CommandError('--erase-active-user needs --redrive', returncode=2)
        if options['redrive'] is not None:
            self._redrive(options['redrive'], options['erase_active_user'])
        else:
            self._list(options['pending'])

    def _redrive(self, closure_id, erase_active_user):
        try:
            closure = gdpr_orchestrator.redrive_closure(
                closure_id, erase_active_user=erase_active_user,
            )
        except (ValueError, SessionRevocationUnavailable) as e:
            raise CommandError(f'closure {closure_id} not re-driven: {e}')
        refresh_erasure_gauges()
        if closure.status == AccountClosureRequest.STATUS_DELETED:
            suffix = ' (issuer not confirmed)' if closure.issuer_unconfirmed else ''
            self.stdout.write(f'closure {closure_id}: erased{suffix}')
        elif self._awaiting_receipts(closure):
            self.stdout.write(f'closure {closure_id}: awaiting receipts')
        else:
            self.stdout.write(self._line(closure))
            raise SystemExit(EXIT_UNFINISHED)

    @staticmethod
    def _awaiting_receipts(closure) -> bool:
        erasure = closure.erasure
        return bool(
            closure.local_erasure_done and not closure.is_erasure_stuck
            and erasure is not None and erasure.state == ErasureRequest.STATE_ERASING
            and erasure.unanswered_owners
        )

    def _list(self, include_pending):
        if not closure_processing_enabled():
            self.stdout.write(
                'account closure processing: disabled (as read by this command; '
                'running workers keep the value they started with)'
            )
        unconfirmed = AccountClosureRequest.objects.filter(issuer_unconfirmed=True).count()
        if unconfirmed or not issuer_confirmed():
            self.stdout.write(f'reported erased, issuer not confirmed: {unconfirmed}')
        rows = AccountClosureRequest.unfinished_erasures().order_by('grace_ends_at', 'pk')
        stuck = rows.filter(erasure_stuck_at__isnull=False)
        for closure in rows if include_pending else stuck:
            self.stdout.write(self._line(closure))
        count = stuck.count()
        self.stdout.write(f'stuck erasures: {count}')
        if count:
            raise SystemExit(EXIT_UNFINISHED)

    @staticmethod
    def _line(closure) -> str:
        overdue = max((timezone.now() - closure.grace_ends_at).days, 0)
        next_at = closure.erasure_next_attempt_at
        return (
            f'closure={closure.pk} '
            f'state={"stuck" if closure.is_erasure_stuck else "pending"} '
            f'attempts={closure.erasure_attempts} '
            f'last_error={closure.erasure_last_error or "-"} '
            f'days_since_grace={overdue} '
            f'next_attempt={next_at.isoformat() if next_at else "-"}'
            f'{" status=grace" if closure.status == closure.STATUS_GRACE else ""}'
            f'{" user=active" if is_user_active(closure.user_id) else ""}'
            f'{" cancelled=yes" if closure.cancelled_at else ""}'
        )
