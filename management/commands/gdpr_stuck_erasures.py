"""List account erasures the worker gave up on, and re-drive one.

    python manage.py gdpr_stuck_erasures                 # stuck only
    python manage.py gdpr_stuck_erasures --pending       # everything in `deleting`
    python manage.py gdpr_stuck_erasures --redrive 42    # by closure id

A re-drive starts one attempt now with a fresh attempt budget; providers that
already have a receipt are not run again. Rows are named by closure id only.

Exit codes:

* 0 — nothing is stuck; or the re-driven erasure completed or now waits for
  its remote owners' receipts;
* 1 — the re-drive was refused: unknown closure, not being erased, under a
  legal hold, or another run owns it (also any unexpected error);
* 2 — bad command line;
* 3 — stuck erasures exist; or the re-driven attempt failed again.
"""
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from stapel_gdpr.metrics import refresh_erasure_gauges
from stapel_gdpr.models import AccountClosureRequest, ErasureRequest
from stapel_gdpr.orchestrator import gdpr_orchestrator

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

    def handle(self, *args, **options):
        if options['redrive'] is not None:
            self._redrive(options['redrive'])
        else:
            self._list(options['pending'])

    def _redrive(self, closure_id):
        try:
            closure = gdpr_orchestrator.redrive_closure(closure_id)
        except ValueError as e:
            raise CommandError(f'closure {closure_id} not re-driven: {e}')
        refresh_erasure_gauges()
        if closure.status == AccountClosureRequest.STATUS_DELETED:
            self.stdout.write(f'closure {closure_id}: erased')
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
        rows = AccountClosureRequest.objects.filter(
            status=AccountClosureRequest.STATUS_DELETING,
        ).order_by('grace_ends_at', 'pk')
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
        )
