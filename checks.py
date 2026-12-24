"""Boot-time checks — the misconfiguration has to be loud at deploy, not at audit.

Every finding this module guards against had the same shape: a mechanism
existed, no consumer wired it, and nothing said so until someone went looking
years later. A ``manage.py check`` that fails at boot is the cheapest place
for that sentence to appear.

* ``gdpr.E001`` — no data-owner inventory. Erasure cannot be certified.
* ``gdpr.E002`` — declared owners that nothing can reach, or providers nobody
  declared. The inventory is wrong, so the receipts it produces mean nothing.
* ``gdpr.W003`` — an escape hatch is open. Not an error (someone chose it),
  but it must never be silent.
* ``gdpr.E004`` — re-registration hashes written outside ``store_hashes``:
  an unverified, probably unsalted digest of an email or a phone number.
* ``gdpr.W005`` — no session-revocation seam resolves, so closure will fail.
* ``gdpr.E006`` — the primary-identity erasure strategy cannot run, so the
  users.User row would survive every erasure.
* ``gdpr.W006`` — a declared data owner has not answered ``gdpr.owner.probe``
  within ``OWNER_ALIVE_MAX_AGE_HOURS``. Its erasures will time out; this says
  so at boot instead of at the first missed deadline.
* ``gdpr.W007`` — ``EXPORT_BUCKET_PREFIX`` is empty, so a peer service may
  name any key in the bucket and have its bytes copied into a user's export.
* ``gdpr.W008`` — a data-subject request is past its acknowledgement deadline
  with nothing sent. A statutory clock, visible where deploys are looked at.
* ``gdpr.E009`` — ``DATA_OWNERS`` names an owner no installed library
  declares, and an installed library declares a name it was plainly meant to
  be. A misspelled owner is inferred *remote*, so nothing refuses it: the
  store is never asked, its part waits out the clock and times out.
* ``gdpr.E010`` — an installed library declares an erasure owner that
  ``DATA_OWNERS`` does not list. No receipt slot is ever created for it, so
  the request has nothing to wait for and reports itself complete over a
  store that still holds the data.
* ``gdpr.W011`` — the same, for a name listed in ``DATA_OWNERS_OPT_OUT``:
  the deployment chose it, and the choice stays visible.
* ``gdpr.W012`` — an owner claims a subject type the host does not list for
  it (or does not list at all). That subject's erasures never reach the
  store, while the same store answers for the subjects the host did list —
  which is what makes the gap invisible.
* ``gdpr.E013`` — the export root is inside a root the web server serves
  (MEDIA_ROOT, STATIC_ROOT, STATICFILES_DIRS). A zip holding everything the
  system knows about a person would be fetchable without authentication and
  cacheable by intermediaries. An **Error**, not a warning, in the spirit of
  ``stapel_core.storage.E001``: this is not a degraded deployment, it is a
  publishing one, and a warning is exactly what let the shipped default run.
* ``gdpr.W013`` — no export root and no export store were named, so the
  archive lives on whichever filesystem the celery worker happens to have.
  With a separate web container the subject is told the export is READY and
  the download answers 500.
* ``gdpr.W014`` — a remote data owner is declared and ``default_storage`` is
  a filesystem store inside a served root, so the slices peers upload land
  there too. They are deleted the moment the archive is assembled, which
  bounds the window rather than closing it.
* ``gdpr.W015`` — ``AccountClosureGuardMiddleware`` is not in ``MIDDLEWARE``:
  an account in its closure grace period, or already erasing, passes every
  endpoint outside this library with a token minted before the closure.
* ``gdpr.W016`` — stapel-notifications is installed in this process and does
  not register a notification type this library requests (the DSAR
  acknowledgement, the staff alert, the export letter). The request is
  dropped as unknown and the acknowledgement clock is missed. A fleet whose
  notifications run elsewhere cannot be asked from here; this check is
  silent there.
* ``gdpr.W017`` — ``ACCOUNT_CLOSURE_PROCESSING_ENABLED`` is off: no account is being
  erased, and closures whose grace ended are waiting.
* ``gdpr.E019`` — ``ACCOUNT_CLOSURE_PROCESSING_ENABLED`` is set to something
  that is not a boolean. It counts as off.
* ``gdpr.W020`` — comm runs over a broker and nothing here revokes sessions
  directly: whether anybody consumes ``user.sessions_revoked`` is unknown.
* ``gdpr.E021`` — the issuer's user table is not known to be in this project,
  so closing an account here leaves it untouched. ``gdpr.W022`` instead, on
  every start, once ``ALLOW_CLOSURE_WITHOUT_ISSUER_ERASURE`` accepts that.
* ``gdpr.I023`` — this project was taken for its own issuer, from its settings.
  Says so because the settings cannot prove it.
* ``gdpr.W018`` — accounts were reported erased without a receipt from a local
  owner that is registered now. It appeared after those erasures, so whatever
  it holds about them was never erased. Database-backed, a count only.
* ``gdpr.W024`` — ``DATA_OWNERS`` lists an identity mirror under a name that
  several services share. No single receipt can close that part.
* ``gdpr.E025`` — ``IDENTITY_MIRRORS`` names a service that no data owner
  stands for: nobody waits for its copy of the user row.
* ``gdpr.W026`` — a service that is not a declared data owner answered as an
  identity mirror. Database-backed.
* ``gdpr.W027`` — ``INACTIVITY_CLOSURE_ENABLED`` is on: accounts without
  activity are closed automatically.
* ``gdpr.W028`` — it is on without an ``INACTIVITY_ACTIVITY_PROVIDER``. Nobody
  can tell whether an account is in use, so none is warned or closed.
* ``gdpr.E029`` — ``INACTIVITY_CLOSURE_ENABLED`` is not a boolean (it counts as
  off), or it is on and a dotted path that belongs to it cannot be used.

E009/E010/W011/W012 are the 2026-09-07 fleet incident, found only by an
external audit: a host listing ``"profiles"``/``"cdn"`` (the app labels;
the libraries declare ``"profile"`` and ``"media"``) and omitting ``video``
and ``agent`` altogether. Four stores were never asked to erase anything and
every request still ended. See :mod:`stapel_gdpr.declarations`.
"""
from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path

from django.core.checks import Error, Info, Warning as CheckWarning, register

from .conf import gdpr_settings, parse_switch
from .declarations import (
    CANONICAL_SEAM,
    installed_owner_declarations,
    nearest_declared_name,
)
from .owners import SUBJECT_ACCOUNT, data_owner_report, subject_types

__all__ = [
    "check_data_owner_names",
    "check_data_owner_registry",
    "check_dsar_deadlines",
    "check_data_owner_liveness",
    "check_closure_guard_wired",
    "check_erased_without_local_owner",
    "check_closure_processing_enabled",
    "check_export_storage",
    "check_identity_mirrors",
    "check_inactivity_closure",
    "check_issuer_location",
    "check_undeclared_mirror_answers",
    "check_requested_notification_types",
    "check_reregistration_hashes",
    "register_checks",
]

_HATCHES = (
    (
        "ALLOW_ERASURE_WITHOUT_RECEIPTS",
        "closures can be marked DELETED without a receipt from every declared "
        "data owner — an erasure this deployment cannot prove happened",
    ),
    (
        "ALLOW_CLOSURE_WITHOUT_SESSION_REVOCATION",
        "account closure proceeds without revoking sessions — every access "
        "token minted before the closure keeps working until it expires",
    ),
)


def check_data_owner_registry(app_configs=None, **kwargs):
    report = data_owner_report()
    problems = []

    if report.unconfigured:
        problems.append(
            Error(
                'STAPEL_GDPR["DATA_OWNERS"] is empty: this deployment has no '
                "inventory of the stores holding personal data.",
                hint=(
                    "List every store (auth, profiles, recordings, billing, "
                    "CDN, search indexes, provider copies...) in "
                    'STAPEL_GDPR["DATA_OWNERS"] and stamp '
                    'STAPEL_GDPR["DATA_OWNERS_VERSION"]. Until then no '
                    "account closure can reach the DELETED status and every "
                    "export is reported to the user as partial."
                ),
                id="gdpr.E001",
            )
        )
    else:
        if report.missing:
            problems.append(
                Error(
                    "Declared GDPR data owners have no registered provider: "
                    f"{', '.join(report.missing)}.",
                    hint=(
                        "Add the provider to GDPR_PROVIDERS, or declare the "
                        'owner as {"name": ..., "kind": "remote"} if it '
                        "confirms erasure over comm."
                    ),
                    id="gdpr.E002",
                )
            )
        if report.undeclared:
            problems.append(
                Error(
                    "GDPR providers are registered but missing from "
                    f'STAPEL_GDPR["DATA_OWNERS"]: {", ".join(report.undeclared)}.',
                    hint=(
                        "An inventory that does not list a store already "
                        "wired in is stale; add the names or drop the "
                        "providers."
                    ),
                    id="gdpr.E002",
                )
            )
        if not report.version:
            problems.append(
                CheckWarning(
                    'STAPEL_GDPR["DATA_OWNERS_VERSION"] is unset, so closures '
                    "cannot record which inventory certified them.",
                    hint='Set a version string and bump it whenever DATA_OWNERS changes.',
                    id="gdpr.W003",
                )
            )

    for name, consequence in _HATCHES:
        if getattr(gdpr_settings, name):
            problems.append(
                CheckWarning(
                    f'STAPEL_GDPR["{name}"] is on: {consequence}.',
                    hint="Remove the setting once the underlying gap is closed.",
                    id="gdpr.W003",
                )
            )

    if not gdpr_settings.EXPORT_BUCKET_PREFIX:
        problems.append(
            CheckWarning(
                'STAPEL_GDPR["EXPORT_BUCKET_PREFIX"] is empty: a peer service '
                "may name any key in the storage bucket as its export part, "
                "and those bytes are copied into an archive the requesting "
                "user downloads.",
                hint=(
                    'Restore the default "gdpr/{correlation_id}/" so a peer '
                    "can only name a key belonging to the export it was "
                    "asked about."
                ),
                id="gdpr.W007",
            )
        )

    from .lifecycle import IDENTITY_ANONYMIZE, IDENTITY_DELETE, _resolve_revoker

    identity_strategy = str(gdpr_settings.PRIMARY_IDENTITY_ERASURE or IDENTITY_ANONYMIZE)
    if identity_strategy not in (IDENTITY_ANONYMIZE, IDENTITY_DELETE):
        from django.utils.module_loading import import_string

        try:
            import_string(identity_strategy)
        except ImportError as e:
            problems.append(
                Error(
                    'STAPEL_GDPR["PRIMARY_IDENTITY_ERASURE"] is neither '
                    f'"{IDENTITY_ANONYMIZE}"/"{IDENTITY_DELETE}" nor an '
                    f"importable erase(user) callable: {e}",
                    hint=(
                        "Every closure would stop short of erasing the "
                        "users.User row and no account would reach DELETED."
                    ),
                    id="gdpr.E006",
                )
            )

    try:
        _, strategy = _resolve_revoker()
    except Exception as e:  # a bad dotted path must not crash `manage.py check`
        problems.append(
            Error(
                f'STAPEL_GDPR["SESSION_REVOKER"] cannot be imported: {e}',
                id="gdpr.E002",
            )
        )
    else:
        if strategy == "none" and not gdpr_settings.ALLOW_CLOSURE_WITHOUT_SESSION_REVOCATION:
            problems.append(
                CheckWarning(
                    "No session-revocation seam resolves, so every account "
                    "closure will fail with SessionRevocationUnavailable.",
                    hint=(
                        'Set STAPEL_GDPR["SESSION_REVOKER"] to a '
                        "revoke(user) callable, install stapel-auth, or "
                        "subscribe to user.sessions_revoked."
                    ),
                    id="gdpr.W005",
                )
            )
        elif strategy == "comm_broker":
            problems.append(
                CheckWarning(
                    "Session revocation on account closure is not confirmed: the "
                    "event user.sessions_revoked is emitted but nothing in this "
                    "deployment is known to consume it.",
                    hint=(
                        "stapel-auth does not subscribe to it. Run stapel-gdpr in "
                        "the same Django project as stapel-auth, or set "
                        'STAPEL_GDPR["SESSION_REVOKER"]. If a service of yours '
                        "does consume the event, silence this id."
                    ),
                    id="gdpr.W020",
                )
            )

    return problems


def check_data_owner_names(app_configs=None, **kwargs):
    """The host's inventory against what the installed libraries declare.

    :func:`check_data_owner_registry` compares ``DATA_OWNERS`` with the
    providers *registered at runtime*, which is why the 2026-09-07 incident
    slipped past it: a misspelled name registers nothing, so it is inferred
    ``remote`` and looks exactly like an owner in another container, and an
    omitted name has nothing to be absent from. This one compares against the
    libraries' own declarations (:mod:`stapel_gdpr.declarations`) — static
    facts of the installed packages, true before any of them is asked
    anything.

    Silent when no owner library is installed here: that is an ordinary
    microservices shape (the erasure service holds no stores of its own) and
    there is nothing to compare against. It is never read as "no owners".
    """
    report = data_owner_report()
    if report.unconfigured:
        return []  # gdpr.E001 already says the louder thing.

    declarations = installed_owner_declarations()
    if not declarations:
        return []

    problems = []
    host_owners = {owner.name: owner for owner in report.owners}
    opted_out = {
        str(name).strip()
        for name in (gdpr_settings.DATA_OWNERS_OPT_OUT or [])
        if str(name).strip()
    }

    # --- gdpr.E009: a name nothing declares, next to one that is declared ---
    misspelled = []
    for name in host_owners:
        if name in declarations:
            continue
        nearest = nearest_declared_name(name, declarations)
        if nearest is None:
            # Unknown here, but this process cannot tell a typo from an owner
            # living in another container. gdpr.W006 catches it when it never
            # answers a probe; guessing would break every microservice.
            continue
        misspelled.append((name, nearest, declarations[nearest].source))
    if misspelled:
        named = "; ".join(
            f'"{name}" -> "{nearest}" (declared by {source})'
            for name, nearest, source in misspelled
        )
        problems.append(
            Error(
                'STAPEL_GDPR["DATA_OWNERS"] names data owners no installed '
                f"library declares: {named}.",
                hint=(
                    "An owner name that matches nothing registered is "
                    "inferred 'remote', so nothing refuses it: the store is "
                    "never asked to erase, its receipt slot waits out "
                    "OWNER_TIMEOUT_HOURS and the erasure times out. An app "
                    "label is not an owner name — the 'cdn' app owns 'media', "
                    "the 'profiles' app owns 'profile'. Use the name the "
                    f"library declares to {CANONICAL_SEAM}."
                ),
                id="gdpr.E009",
            )
        )

    # --- gdpr.E010 / gdpr.W011: an installed store nobody asks ---
    # A name gdpr.E009 already told the host to write is not ALSO a missing
    # owner: one edit fixes both, and reporting it twice reads as two stores
    # to go and find.
    renamed_to = {nearest for _, nearest, _ in misspelled}
    absent, deliberate = [], []
    for name, declaration in sorted(declarations.items()):
        if name in host_owners or name in renamed_to:
            continue
        described = f'"{name}"'
        if declaration.subject_types:
            described += f" (claims {', '.join(declaration.subject_types)})"
        described += f", declared by {declaration.source}"
        (deliberate if name in opted_out else absent).append(described)
    if absent:
        problems.append(
            Error(
                "Installed libraries declare GDPR data owners that "
                f'STAPEL_GDPR["DATA_OWNERS"] does not list: {"; ".join(absent)}.',
                hint=(
                    "No receipt slot is ever created for an owner the "
                    "inventory does not name, so the erasure has nothing to "
                    "wait for and completes over a store that still holds "
                    "the data — the failure mode has no symptom at all. Add "
                    "the name (with the subject types it claims) and bump "
                    'STAPEL_GDPR["DATA_OWNERS_VERSION"], or name it in '
                    'STAPEL_GDPR["DATA_OWNERS_OPT_OUT"] if this deployment '
                    "deliberately does not ask it."
                ),
                id="gdpr.E010",
            )
        )
    if deliberate:
        problems.append(
            CheckWarning(
                'STAPEL_GDPR["DATA_OWNERS_OPT_OUT"] excludes installed data '
                f"owners from every erasure: {'; '.join(deliberate)}.",
                hint=(
                    "These stores are never asked to erase anything and no "
                    "erasure waits for them. Remove the opt-out once they "
                    "are wired, or record why they are exempt."
                ),
                id="gdpr.W011",
            )
        )

    # --- gdpr.W012: a subject the owner erases and the host never names ---
    host_subjects = set(subject_types())
    unlisted = []
    for name, owner in host_owners.items():
        declaration = declarations.get(name)
        if declaration is None or not declaration.subject_types:
            continue
        for claimed in declaration.subject_types:
            if claimed not in owner.subjects:
                unlisted.append(
                    f'"{name}" claims {claimed!r}, which its DATA_OWNERS entry '
                    "does not list"
                )
            elif claimed not in host_subjects:
                unlisted.append(
                    f'"{name}" claims {claimed!r}, which is not in '
                    'STAPEL_GDPR["SUBJECT_TYPES"]'
                )
    if unlisted:
        problems.append(
            CheckWarning(
                "Declared data owners can erase subject types this host does "
                f"not ask them about: {'; '.join(unlisted)}.",
                hint=(
                    "The owner gets a receipt slot only for the subjects its "
                    "DATA_OWNERS entry lists, so those erasures never reach "
                    "it — while the same owner answers for the subjects that "
                    "were listed, which is what keeps the gap invisible. "
                    'Give the entry its subject types ({"cdn": ["account", '
                    '"workspace", "file"]}) and add any missing type to '
                    'STAPEL_GDPR["SUBJECT_TYPES"].'
                ),
                id="gdpr.W012",
            )
        )

    return problems


def check_reregistration_hashes(app_configs=None, databases=None, **kwargs):
    """Report rows written outside ``store_hashes`` (unknown digest format).

    Database-backed, so it obeys Django's contract for such checks
    (``django.core.checks.database.check_database_backends`` is the canonical
    example): *databases* names the aliases the caller opted into — ``migrate``
    and ``manage.py check --database <alias>`` pass them, everything else
    passes ``None``, which means "query nothing". A boot smoke test that runs
    without a database is exactly that caller, and it must get an empty list,
    not a traceback.
    """
    from django.core.exceptions import ImproperlyConfigured
    from django.db import DatabaseError, router

    from .models import ReRegistrationHash

    if not databases:
        return []

    problems = []
    for alias in databases:
        # The router decides where this model lives; an alias that does not
        # hold it has nothing to say about it.
        if not router.allow_migrate_model(alias, ReRegistrationHash):
            continue
        try:
            count = ReRegistrationHash.objects.using(alias).exclude(
                scheme__in=[
                    ReRegistrationHash.SCHEME_HMAC_V1,
                    # Pre-0003 rows are grandfathered: they age out with
                    # retention and cannot be attributed to a writer any more.
                    ReRegistrationHash.SCHEME_LEGACY,
                ],
            ).count()
        except (DatabaseError, ImproperlyConfigured):
            # Unmigrated, unreachable, or not configured at all (the dummy
            # backend raises ImproperlyConfigured, not DatabaseError): a
            # deployment check reports what it can see and stays silent about
            # what it cannot reach. It is not the place to fail the boot for
            # an absent database.
            continue

        if not count:
            continue
        problems.append(
            Error(
                f"{count} ReRegistrationHash rows in database {alias!r} were "
                "written outside stapel_gdpr.reregistration.store_hashes and "
                "carry an unverified digest format.",
                hint=(
                    "An unsalted SHA-256 of a normalized email or phone number "
                    "is recoverable from a dictionary. Point every writer at "
                    "stapel_gdpr.reregistration.store_hashes and clear the old "
                    "rows with `manage.py gdpr_purge_unverified_hashes`."
                ),
                id="gdpr.E004",
            )
        )
    return problems


def _db_query(databases, model, query):
    """Run *query* against the first alias that actually holds *model*.

    Same contract as :func:`check_reregistration_hashes`: *databases* names
    the aliases the caller opted into, ``None`` means "query nothing", and an
    unmigrated or unreachable database is silence, never a traceback. A boot
    smoke test with no database must get an empty finding list.
    """
    from django.core.exceptions import ImproperlyConfigured
    from django.db import DatabaseError, router

    if not databases:
        return None
    for alias in databases:
        if not router.allow_migrate_model(alias, model):
            continue
        try:
            return query(alias)
        except (DatabaseError, ImproperlyConfigured):
            continue
    return None


def check_data_owner_liveness(app_configs=None, databases=None, **kwargs):
    """``gdpr.W006`` — declared owners that have not proven they are listening.

    Reads ``DataOwnerHealth``, which ``probe_data_owners`` fills from the
    owners' own ``gdpr.owner.alive`` answers. Database-backed on purpose: the
    finding has to fire on every boot of the service that owns the table, so
    a silent owner is named at deploy rather than discovered when an erasure
    times out thirty days later.
    """
    from django.utils import timezone

    from .models import DataOwnerHealth

    report = data_owner_report()
    if report.unconfigured:
        return []  # gdpr.E001 already says the louder thing.

    max_age = timedelta(hours=float(gdpr_settings.OWNER_ALIVE_MAX_AGE_HOURS or 48))
    cutoff = timezone.now() - max_age

    rows = _db_query(
        databases,
        DataOwnerHealth,
        lambda alias: {
            row.owner: row
            for row in DataOwnerHealth.objects.using(alias).all()
        },
    )
    if rows is None:
        return []

    silent, never = [], []
    for owner in report.owners:
        row = rows.get(owner.name)
        if row is None or row.last_alive_at is None:
            never.append(owner.name)
        elif row.last_alive_at < cutoff:
            silent.append(f"{owner.name} (last alive {row.last_alive_at.isoformat()})")

    problems = []
    if never or silent:
        named = ", ".join(sorted(never) + sorted(silent))
        problems.append(
            CheckWarning(
                "Declared GDPR data owners have not answered gdpr.owner.probe "
                f"in the last {max_age}: {named}.",
                hint=(
                    "Every erasure naming a subject these owners claim will "
                    "time out. Check that each one runs a consume_actions "
                    "process subscribed to gdpr.erasure.requested and answers "
                    "gdpr.owner.alive from the same subscriber, and that "
                    "probe_data_owners is in this service's beat schedule "
                    "(get_gdpr_beat_schedule)."
                ),
                id="gdpr.W006",
            )
        )
    return problems


def check_dsar_deadlines(app_configs=None, databases=None, **kwargs):
    """``gdpr.W008`` — data-subject requests past their acknowledgement clock.

    The acknowledgement is automated at intake, so a row here means the
    notification could not be requested — the one failure that turns a met
    statutory deadline into a missed one without anything looking wrong.

    Numbered W008, not the W007 the spec asked for: ``gdpr.W007`` has been
    the ``EXPORT_BUCKET_PREFIX`` warning since 0.4.x, and silently reusing a
    published check id would break every deployment that silenced it.
    """
    from django.utils import timezone

    from .models import DsarRequest

    open_states = [
        DsarRequest.STATE_RECEIVED,
        DsarRequest.STATE_ACKNOWLEDGED,
        DsarRequest.STATE_IN_PROGRESS,
    ]
    count = _db_query(
        databases,
        DsarRequest,
        lambda alias: DsarRequest.objects.using(alias).filter(
            ack_sent_at__isnull=True,
            ack_due_at__lte=timezone.now(),
            state__in=open_states,
        ).count(),
    )
    if not count:
        return []
    return [
        CheckWarning(
            f"{count} data-subject request(s) are past their acknowledgement "
            "deadline with no acknowledgement sent.",
            hint=(
                "The acknowledgement is sent automatically at intake, so this "
                "means stapel_core.notifications could not be reached. Check "
                "the notifications transport, then resolve the queue at "
                "GET /gdpr/api/v1/dsar."
            ),
            id="gdpr.W008",
        )
    ]


# =============================================================================
# Export storage — gdpr.E013 / gdpr.W013 / gdpr.W014
# =============================================================================


def _served_roots() -> list[tuple[str, Path]]:
    """Roots an ordinary static/media location block hands to the internet."""
    from django.conf import settings

    roots: list[tuple[str, Path]] = []
    for name in ("MEDIA_ROOT", "STATIC_ROOT"):
        value = getattr(settings, name, None)
        if value:
            roots.append((name, Path(os.fspath(value))))
    for index, entry in enumerate(getattr(settings, "STATICFILES_DIRS", None) or []):
        # An entry may be a (prefix, path) pair.
        path = entry[1] if isinstance(entry, (tuple, list)) and len(entry) == 2 else entry
        if path:
            roots.append((f"STATICFILES_DIRS[{index}]", Path(os.fspath(path))))
    return roots


def _resolve(path: Path) -> Path:
    """Absolute, symlink-free where possible — the shape nginx would alias."""
    try:
        return path.resolve()
    except OSError:  # pragma: no cover - unreadable parent
        return Path(os.path.abspath(path))


def _is_inside(path: Path, parent: Path) -> bool:
    resolved, root = _resolve(path), _resolve(parent)
    return resolved == root or resolved.is_relative_to(root)


def _default_storage_is_served() -> str:
    """Name of the served root ``default_storage`` writes into, or ""."""
    from django.core.files.storage import FileSystemStorage, default_storage

    if not isinstance(default_storage, FileSystemStorage):
        return ""
    try:
        location = Path(default_storage.location)
    except Exception:  # pragma: no cover - exotic backend
        return ""
    for name, root in _served_roots():
        if _is_inside(location, root):
            return name
    return ""


def check_export_storage(app_configs=None, **kwargs):
    """``gdpr.E013`` / ``gdpr.W013`` / ``gdpr.W014`` — where an export lands.

    Until 0.7.0 the roots defaulted to ``MEDIA_ROOT/gdpr/``, and the ordinary
    Django/nginx shape serves MEDIA_ROOT as static files. A complete
    personal-data archive therefore sat at a guessable URL, unauthenticated
    and cacheable by every intermediary — the library's own default was the
    vulnerability, so the deployment that reads nothing is the one this has
    to protect. The default moved off every served root; this refuses the
    deployments that would put it back.
    """

    from . import export_store
    from .owners import data_owner_report

    problems = []
    candidates = [
        ("the export root", export_store.export_root()),
        ("the archive root", export_store.archive_root()),
        ("the staging root", export_store.staging_root()),
    ]
    # One finding per cause. The archive and staging roots derive from the
    # export root, so a served EXPORT_ROOT must not be reported three times:
    # a root already named covers everything underneath it.
    reported: list[Path] = []
    for label, root in candidates:
        if any(_is_inside(root, named) for named in reported):
            continue
        for served_name, served in _served_roots():
            if not _is_inside(root, served):
                continue
            reported.append(root)
            problems.append(
                Error(
                    f"{label} for personal-data exports ({root}) is inside "
                    f"{served_name} ({served}).",
                    hint=(
                        "The ordinary Django/nginx shape serves that root as "
                        "static files (location /media { alias ...; }, often "
                        "with Cache-Control: public), so a ZIP holding "
                        "everything this system knows about a person would be "
                        "downloadable without authentication and cacheable by "
                        "every proxy in between. Point "
                        'STAPEL_GDPR["EXPORT_ROOT"] at a directory no static '
                        "or media location block can reach, or configure "
                        f'settings.STORAGES["{export_store.EXPORT_STORAGE_ALIAS}"] '
                        "with a private object store. The archive is streamed "
                        "through the authenticated download endpoint; it "
                        "never needs a URL."
                    ),
                    id="gdpr.E013",
                )
            )
            break  # one finding per root; the first served parent names it

    if problems:
        return problems  # E013 already says the louder thing about this root.

    if not export_store.export_root_is_explicit() and not export_store.export_storage_is_shared():
        problems.append(
            CheckWarning(
                "No export root or export store is configured, so archives go "
                f"to {export_store.export_root()} — a path local to whichever "
                "process wrote it.",
                hint=(
                    "Fine for a monolith. When the celery worker and the web "
                    "process are separate containers, the worker writes the "
                    "ZIP, the subject is told the export is READY, and the "
                    "download answers 500 with 'archive missing' — data "
                    "portability that silently does not work. Name a shared "
                    'volume in STAPEL_GDPR["EXPORT_ROOT"], or point '
                    f'settings.STORAGES["{export_store.EXPORT_STORAGE_ALIAS}"] '
                    "at an object store both processes can read. Either way, "
                    "keep it off MEDIA_ROOT."
                ),
                id="gdpr.W013",
            )
        )

    served_name = _default_storage_is_served()
    if served_name:
        remote_owners = sorted(
            owner.name
            for owner in data_owner_report().owners
            if getattr(owner, "kind", "") == "remote"
        )
        if remote_owners:
            problems.append(
                CheckWarning(
                    "Remote data owners (" + ", ".join(remote_owners) + ") upload "
                    "their slice of a subject's export to default_storage, which "
                    f"is a filesystem store inside {served_name}.",
                    hint=(
                        "Those slices are personal data at a URL nothing "
                        "authenticates. stapel-gdpr deletes each one as soon as "
                        "it is folded into the archive, so the window is minutes "
                        "rather than forever — but the window exists. Give "
                        "default_storage a private backend, or serve MEDIA_ROOT "
                        "through an authenticated handler. "
                        'STAPEL_GDPR["EXPORT_BUCKET_PREFIX"] already confines '
                        "peers to their own export's keys."
                    ),
                    id="gdpr.W014",
                )
            )

    return problems


CLOSURE_GUARD = "stapel_gdpr.guards.AccountClosureGuardMiddleware"

#: Every notification type this library requests (dsar.py, inactivity.py, orchestrator.py).
REQUESTED_NOTIFICATION_TYPES = (
    "gdpr.dsar.received",
    "gdpr.dsar.opened",
    "gdpr.export_ready",
    "gdpr.inactivity_warning",
    "gdpr.inactivity_closed",
)


def check_closure_guard_wired(app_configs=None, **kwargs):
    """``gdpr.W015`` — the fleet-wide closure guard is not in MIDDLEWARE."""
    from django.conf import settings

    if CLOSURE_GUARD in list(getattr(settings, "MIDDLEWARE", None) or []):
        return []
    return [
        CheckWarning(
            "AccountClosureGuardMiddleware is not in MIDDLEWARE: an account "
            "in its closure grace period or being erased keeps using every "
            "endpoint outside stapel-gdpr with its existing token.",
            hint=f'Add "{CLOSURE_GUARD}" to MIDDLEWARE after the '
                 "authentication middleware.",
            id="gdpr.W015",
        )
    ]


def check_requested_notification_types(app_configs=None, **kwargs):
    """``gdpr.W016`` — a type this library requests is not registered."""
    from django.apps import apps

    if not apps.is_installed("stapel_notifications"):
        return []
    try:
        from stapel_notifications.routing import registered_types
    except ImportError:
        return []
    known = set(registered_types())
    missing = [t for t in REQUESTED_NOTIFICATION_TYPES if t not in known]
    if not missing:
        return []
    return [
        CheckWarning(
            "stapel-notifications does not register notification type(s) "
            f"{', '.join(missing)} that stapel-gdpr requests: those letters "
            "are dropped as unknown, including the statutory DSAR "
            "acknowledgement.",
            hint="Upgrade stapel-notifications (the DSAR types ship from "
                 "0.28.0), or register them in STAPEL_NOTIFICATIONS['TYPES'].",
            id="gdpr.W016",
        )
    ]


def check_closure_processing_enabled(app_configs=None, **kwargs):
    """``gdpr.W017`` — the stop switch is on; ``gdpr.E019`` — it is unreadable."""
    from .orchestrator import closure_processing_switch

    switch = closure_processing_switch()
    if switch is None:
        return [
            Error(
                'STAPEL_GDPR["ACCOUNT_CLOSURE_PROCESSING_ENABLED"] is '
                f"{gdpr_settings.ACCOUNT_CLOSURE_PROCESSING_ENABLED!r}, which is "
                "not a boolean. It is treated as off: no account closure is "
                "being processed.",
                hint="Use true or false (also 1/0, yes/no, on/off).",
                id="gdpr.E019",
            )
        ]
    if switch:
        return []
    return [
        CheckWarning(
            'STAPEL_GDPR["ACCOUNT_CLOSURE_PROCESSING_ENABLED"] is off: no account '
            "erasure is started, retried or completed. Entity erasures and "
            "erasures opened directly are not covered.",
            hint="Meant for a rollout or an incident. Turn it back on; the "
                 "statutory clock of every waiting closure keeps running.",
            id="gdpr.W017",
        )
    ]


INACTIVITY_TASK = "stapel_gdpr.tasks.check_inactive_accounts"


def check_inactivity_closure(app_configs=None, **kwargs):
    """``gdpr.W027`` / ``W028`` / ``E029`` — automatic closure by inactivity."""
    from django.conf import settings
    from django.utils.module_loading import import_string

    from . import inactivity

    switch = inactivity.closure_switch()
    if switch is None:
        return [
            Error(
                f'STAPEL_GDPR["{inactivity.SWITCH}"] is '
                f"{gdpr_settings.INACTIVITY_CLOSURE_ENABLED!r}, which is not a "
                "boolean. It is treated as off.",
                hint="Use true or false (also 1/0, yes/no, on/off).",
                id="gdpr.E029",
            )
        ]
    if not switch:
        return []

    hint = f'Set STAPEL_GDPR["{inactivity.SWITCH}"] to False to stop it.'
    schedule = getattr(settings, "CELERY_BEAT_SCHEDULE", None)
    if isinstance(schedule, dict) and not any(
        isinstance(entry, dict) and entry.get("task") == INACTIVITY_TASK
        for entry in schedule.values()
    ):
        hint += (
            " CELERY_BEAT_SCHEDULE does not contain the task: inside the "
            "settings module call get_gdpr_beat_schedule(inactivity_closure=True)."
        )
    problems = [
        CheckWarning(
            "Automatic closure by inactivity is ENABLED: an account without "
            f"activity for {inactivity.THRESHOLD.days} days is closed, no earlier "
            f"than {inactivity.FINAL_WARNING_LEAD.days} days after its final "
            "warning letter, and erased after the grace period.",
            hint=hint,
            id="gdpr.W027",
        )
    ]
    for key in (inactivity.ACTIVITY_PROVIDER, inactivity.VETO):
        dotted = str(getattr(gdpr_settings, key) or "")
        if not dotted:
            continue
        try:
            usable = callable(import_string(dotted))
        except Exception:  # noqa: BLE001 - the module may raise anything
            usable = False
        if not usable:
            problems.append(
                Error(
                    f'STAPEL_GDPR["{key}"]={dotted!r} cannot be imported or is '
                    "not callable. No account is closed by inactivity.",
                    hint="Point it at a callable that takes the user.",
                    id="gdpr.E029",
                )
            )
    if not gdpr_settings.INACTIVITY_ACTIVITY_PROVIDER:
        problems.append(
            CheckWarning(
                "Automatic closure by inactivity is enabled, but no activity "
                "provider is registered: whether an account is in use is not "
                "known, so none is warned or closed.",
                hint=f'Set STAPEL_GDPR["{inactivity.ACTIVITY_PROVIDER}"] to a '
                     "callable last_activity(user) -> datetime | None. last_login "
                     "alone does not show the use of a refreshed session.",
                id="gdpr.W028",
            )
        )
    return problems


_ISSUER_UNCONFIRMED = (
    "stapel-auth is not installed in this project, and nothing shows that the "
    "issuer's user table is here. When an account is closed: the user row at "
    "the issuer is neither deactivated nor erased; its sessions are not revoked "
    "unless SESSION_REVOKER is set or something consumes user.sessions_revoked; "
    "and the closure can still be reported erased."
)


def check_issuer_location(app_configs=None, **kwargs):
    """``gdpr.E021`` / ``W022`` / ``I023`` — whose user row does a closure erase?"""
    from .lifecycle import ISSUER_LOCAL, ISSUER_STAPEL_AUTH, issuer_location

    location = issuer_location()
    if location == ISSUER_STAPEL_AUTH:
        return []
    if location == ISSUER_LOCAL:
        return [
            Info(
                "This project is treated as its own issuer: stapel-auth is not "
                "installed, no setting marks it as a consumer of another issuer, "
                "and it settles session revocation itself.",
                hint="Wrong if sessions are issued by another project: a closure "
                     "here would not reach the user row there.",
                id="gdpr.I023",
            )
        ]
    accepted = gdpr_settings.ALLOW_CLOSURE_WITHOUT_ISSUER_ERASURE
    if parse_switch(accepted):
        return [
            CheckWarning(
                _ISSUER_UNCONFIRMED,
                hint="Accepted with ALLOW_CLOSURE_WITHOUT_ISSUER_ERASURE. Erasures "
                     "completed here are marked issuer_unconfirmed.",
                id="gdpr.W022",
            )
        ]
    unread = (
        f" Its current value {accepted!r} is not a boolean and counts as not accepted."
        if parse_switch(accepted) is None else ""
    )
    return [
        Error(
            _ISSUER_UNCONFIRMED,
            hint=(
                "Run stapel-gdpr in the same Django project as stapel-auth. If this "
                "project is itself the issuer, with its own authentication, set "
                'STAPEL_GDPR["SESSION_REVOKER"] and leave JWT_CREATE_USERS_FROM_TOKEN '
                "off. If the issuer is elsewhere and you erase the account there by "
                "other means, accept the above with "
                'STAPEL_GDPR["ALLOW_CLOSURE_WITHOUT_ISSUER_ERASURE"] = True.' + unread
            ),
            id="gdpr.E021",
        )
    ]


def check_erased_without_local_owner(app_configs=None, databases=None, **kwargs):
    """``gdpr.W018`` — erased accounts a local owner was never asked about.

    One COUNT per registered local owner. Django runs it only where database
    checks are asked for (``migrate``, ``check --database``), like W006/W008.
    """
    from django.db.models import Exists, OuterRef

    from .models import AccountClosureRequest, ErasurePart

    def count(alias, owner):
        receipt = ErasurePart.objects.using(alias).filter(
            request__closure=OuterRef("pk"), owner=owner, state=ErasurePart.STATE_DONE,
        )
        return AccountClosureRequest.objects.using(alias).filter(
            ~Exists(receipt), status=AccountClosureRequest.STATUS_DELETED,
        ).count()

    report = data_owner_report()
    found = {}
    for owner in report.owners_for(SUBJECT_ACCOUNT):
        if owner.is_local and owner.name not in report.missing:
            n = _db_query(databases, AccountClosureRequest,
                          lambda alias, name=owner.name: count(alias, name))
            if n:
                found[owner.name] = n
    if not found:
        return []
    return [
        CheckWarning(
            "Accounts were reported erased without a receipt from a local data "
            "owner that is registered now: "
            + ", ".join(f"{name}: {n}" for name, n in sorted(found.items())) + ".",
            hint=(
                "The owner was added after those erasures and may still hold "
                "their data. Nothing repairs this automatically: its provider "
                "cannot find rows by an e-mail that was erased. Review its "
                "store by user id, then silence this id."
            ),
            id="gdpr.W018",
        )
    ]


def check_identity_mirrors(app_configs=None, **kwargs):
    """``gdpr.W024`` / ``gdpr.E025`` — the inventory of identity copies.

    W024 is a warning although only configuration is wrong: an existing host
    must be able to start and migrate this release, and the state is safe
    meanwhile (the part stays open, nothing is reported complete). E025 can
    only follow from a setting that is new here.
    """
    from . import mirrors

    report = data_owner_report()
    if report.unconfigured:
        return []  # gdpr.E001 already says the louder thing.

    problems = []
    listed = mirrors.declared_services()
    shared = [o.name for o in mirrors.mirror_owners(report) if mirrors.is_shared(o.name)]
    if shared and len(listed) != 1:
        consequence = (
            f"The part is done only when each of {', '.join(listed)} has answered."
            if listed else
            'STAPEL_GDPR["IDENTITY_MIRRORS"] does not list those services, so no '
            "receipt can close the part and no account erasure completes."
        )
        problems.append(
            CheckWarning(
                'STAPEL_GDPR["DATA_OWNERS"] lists identity mirrors under a name '
                f"that several services can share: {', '.join(shared)}. {consequence}",
                hint=(
                    "Declare one owner per service that keeps a copy of the user "
                    'row, "identity_mirror:<service>", where <service> is its '
                    "STAPEL_SERVICE_NAME, else its SERVICE_NAME; set one in every "
                    "such service (stapel-core 0.81.0 or newer). Until then list "
                    'the services in STAPEL_GDPR["IDENTITY_MIRRORS"].'
                ),
                id="gdpr.W024",
            )
        )
    covered = mirrors.covered_services(report)
    missing = [mirrors.owner_label(s) for s in listed if s not in covered]
    if missing:
        problems.append(
            Error(
                'Services in STAPEL_GDPR["IDENTITY_MIRRORS"] have no data owner '
                f"claiming \"account\": {', '.join(missing)}.",
                hint=(
                    "They keep a copy of the user row and no erasure waits for "
                    'them, so none is reported complete. Add the names to '
                    'STAPEL_GDPR["DATA_OWNERS"] and bump DATA_OWNERS_VERSION.'
                ),
                id="gdpr.E025",
            )
        )
    return problems


def check_undeclared_mirror_answers(app_configs=None, databases=None, **kwargs):
    """``gdpr.W026`` — identity mirrors known only because they answered."""
    from django.db.models import Q

    from . import mirrors
    from .models import MirrorHold

    report = data_owner_report()
    if report.unconfigured:
        return []

    def answered(alias):
        holds = MirrorHold.objects.using(alias).filter(
            reason__in=[MirrorHold.REASON_ALIVE, MirrorHold.REASON_RECEIPT],
        ).exclude(
            # Nobody can say which service it was once the erasure is over.
            service="", request__state="deleted",
        ).exclude(
            ~Q(registry_version=report.version), service="",
        ).values_list("service", flat=True).distinct()
        return {
            mirrors.service_in(o) for o in mirrors.alive_names(report, using=alias)
        } | set(holds)

    found = _db_query(databases, MirrorHold, answered) or set()
    missing = sorted(mirrors.owner_label(s) for s in found - mirrors.covered_services(report))
    if not missing:
        return []
    return [
        CheckWarning(
            "Services that are not declared data owners answer as identity "
            f"mirrors: {', '.join(missing)}.",
            hint=(
                "They keep a copy of the user row, and account erasures are held "
                "open for them (mirror_problems). Add the names to "
                'STAPEL_GDPR["DATA_OWNERS"] and change DATA_OWNERS_VERSION; for a '
                "service that is not named, set its STAPEL_SERVICE_NAME first. "
                "Then review earlier erasures with "
                "`manage.py gdpr_audit_mirror_receipts`."
            ),
            id="gdpr.W026",
        )
    ]


def register_checks() -> None:
    """Called from ``AppConfig.ready``; idempotent."""
    register(check_data_owner_registry, "gdpr")
    register(check_data_owner_names, "gdpr")
    register(check_export_storage, "gdpr")
    register(check_closure_guard_wired, "gdpr")
    register(check_requested_notification_types, "gdpr")
    register(check_closure_processing_enabled, "gdpr")
    register(check_inactivity_closure, "gdpr")
    register(check_issuer_location, "gdpr")
    register(check_identity_mirrors, "gdpr")
    register(check_undeclared_mirror_answers, "gdpr", "database")
    register(check_reregistration_hashes, "gdpr", "database")
    register(check_erased_without_local_owner, "gdpr", "database")
    register(check_data_owner_liveness, "gdpr", "database")
    register(check_dsar_deadlines, "gdpr", "database")
