"""Account lifecycle seam — deactivation, revocation, and the closed-account gate.

Why this module exists. Closure used to deactivate through
``User.objects.filter(pk=...).update(is_active=False)``. ``QuerySet.update``
issues raw SQL: no ``pre_save``/``post_save``, therefore none of the
observers a host wires onto the user row ever fire — including stapel-auth's
activation observer, the single place that announces ``user.deactivated``.
The consequence was not cosmetic: nothing revoked the user's sessions, so
every access token minted before the closure kept working for its full
lifetime.

Four things close that, and they are separate on purpose:

1. :func:`set_active` writes through the model instance, so every registered
   observer sees the transition (stapel-auth's included) and the events it
   announces actually leave.
2. :func:`revoke_sessions` revokes live sessions and access JTIs through a
   resolvable seam, and **fails closed** when no seam resolves — a closure
   that cannot revoke is a closure that does not happen. Escape hatch:
   ``ALLOW_CLOSURE_WITHOUT_SESSION_REVOCATION``.
3. :func:`access_state` is the server-side answer to "is this account
   closed?", read from the closure row rather than from ``is_active``.
   ``is_active`` is a plain flag that an admin or a script can set (a token
   cannot: stapel-core does not sync it from the claim), so the gate in
   :mod:`stapel_gdpr.guards` keeps refusing a deleting account even if
   something re-activates the user behind our back.
4. :func:`erase_identity` erases the primary user row itself. Providers
   deleted their own adjunct tables and every one of them left ``users.User``
   — email, phone, password hash — untouched, because the row belonged to
   none of them. It belongs to the closure, so the closure erases it, and
   verifies the result instead of trusting a provider's ``anonymize()``.
"""
from __future__ import annotations

import logging
import re

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction

from stapel_core.gdpr import identity as _core_identity

from .conf import gdpr_settings
from .errors import SessionRevocationUnavailable
from .reregistration import _matching_hashes, _normalize, compute_hash

logger = logging.getLogger(__name__)

#: Action announcing that a closure revoked every session of a user. Emitted
#: on every closure so that a remote auth service can revoke its own rows.
SESSIONS_REVOKED_ACTION = "user.sessions_revoked"

#: Account is usable.
ACCESS_ACTIVE = "active"
#: Closure requested, grace period running — reversible by the user.
ACCESS_CLOSING = "closing"
#: Erasure under way. Server-side access is refused from here on.
ACCESS_DELETING = "deleting"
#: Erasure finished.
ACCESS_DELETED = "deleted"

#: States that must be refused server-side, whatever a token claims.
DENIED_STATES = (ACCESS_DELETING, ACCESS_DELETED)

#: Scrub the identity in place, keeping the primary key so foreign keys across
#: the fleet stay resolvable and the closure row can still be found.
IDENTITY_ANONYMIZE = "anonymize"
#: Delete the row outright. Correct only where nothing else references it.
IDENTITY_DELETE = "delete"

__all__ = [
    "ACCESS_ACTIVE",
    "ACCESS_CLOSING",
    "ACCESS_DELETED",
    "ACCESS_DELETING",
    "DENIED_STATES",
    "IDENTITY_ANONYMIZE",
    "IDENTITY_DELETE",
    "SESSIONS_REVOKED_ACTION",
    "access_state",
    "erase_identity",
    "find_user",
    "identity_left",
    "identity_unproven",
    "is_access_denied",
    "is_erased",
    "issuer_confirmed",
    "issuer_location",
    "not_erased",
    "is_user_active",
    "is_user_on_file",
    "revoke_sessions",
    "set_active",
    "unerased_fields",
]


def set_active(user_id, active: bool, *, reason: str | None = None) -> bool:
    """Flip ``is_active`` through the model so observers fire. True on change.

    Never use ``QuerySet.update()`` for this: it bypasses the signal pair
    stapel-auth's activation observer is built on, and a deactivation nobody
    is told about propagates nowhere.
    """
    User = get_user_model()
    user = User.objects.filter(pk=user_id).first()
    if user is None:
        logger.warning("GDPR lifecycle: user %s not found for is_active=%s", user_id, active)
        return False
    if bool(user.is_active) == bool(active):
        return False
    # stapel-auth's observer reads these off the instance; a plain field flip
    # carries no context and the schema marks both optional.
    if reason:
        setattr(user, "_stapel_auth_deactivation_reason", reason)
    try:
        user.is_active = bool(active)
        user.save(update_fields=["is_active"])
    finally:
        if hasattr(user, "_stapel_auth_deactivation_reason"):
            delattr(user, "_stapel_auth_deactivation_reason")
    return True


def is_user_active(user_id) -> bool:
    """True when the account's own ``is_active`` flag is up.

    A closure clears it and only a cancellation sets it again, so on a closure
    that is being erased a set flag means somebody reopened the account. Logins
    prove nothing here: a user in grace may log in to cancel. A deleted row is
    not active.

    This reads the local user table. In a split fleet that is this service's
    own copy: an account restored only in the auth service is not seen.
    """
    return get_user_model().objects.filter(pk=user_id, is_active=True).exists()


def _resolve_revoker():
    """Return ``(callable|None, strategy)`` for session revocation."""
    from django.utils.module_loading import import_string

    configured = str(gdpr_settings.SESSION_REVOKER or "")
    if configured:
        return import_string(configured), "configured"

    from django.apps import apps

    # Importability is not availability: the package can sit on sys.path in a
    # workspace checkout while its models have no app registry to live in.
    # Only an *installed* stapel-auth owns session rows to revoke.
    if apps.is_installed("stapel_auth"):
        try:
            from stapel_auth.sessions.services import SessionService

            return SessionService.revoke_all, "stapel_auth"
        except Exception as e:  # pragma: no cover - depends on the host's installs
            logger.error("stapel-auth is installed but its session service is unusable: %s", e)

    from stapel_core.comm import action_registry, comm_setting

    if action_registry.handlers(SESSIONS_REVOKED_ACTION):
        return None, "comm_inprocess"
    if comm_setting("ACTION_TRANSPORT", "inprocess") != "inprocess":
        # A broker transport: the emit below is durable, so revocation is
        # the consumer's job and its absence is not observable from here.
        return None, "comm_broker"
    return None, "none"


def revoke_sessions(user_id, *, emit=None) -> str:
    """Revoke every session/access JTI of *user_id*. Returns the strategy used.

    Raises :class:`SessionRevocationUnavailable` when nothing can revoke and
    the ``ALLOW_CLOSURE_WITHOUT_SESSION_REVOCATION`` hatch is closed — the
    caller is expected to let that abort the closure transaction rather than
    record a closure whose sessions stayed alive.

    *emit* is the emitter of the surrounding ``mutate_and_emit()`` block when
    there is one, so the announcement is part of the same outbox unit.
    """
    revoker, strategy = _resolve_revoker()

    if strategy == "none":
        if not gdpr_settings.ALLOW_CLOSURE_WITHOUT_SESSION_REVOCATION:
            raise SessionRevocationUnavailable(
                "no session-revocation seam resolved: set "
                'STAPEL_GDPR["SESSION_REVOKER"], subscribe to '
                f"{SESSIONS_REVOKED_ACTION}, or accept live tokens after "
                'closure with STAPEL_GDPR["ALLOW_CLOSURE_WITHOUT_SESSION_'
                'REVOCATION"] = True'
            )
        logger.warning(
            "GDPR closure revokes no sessions for user %s "
            "(ALLOW_CLOSURE_WITHOUT_SESSION_REVOCATION is on): every access "
            "token minted before the closure stays valid until it expires",
            user_id,
        )

    if revoker is not None:
        User = get_user_model()
        user = User.objects.filter(pk=user_id).first()
        if user is not None:
            revoker(user)

    payload = {"user_id": str(user_id), "reason": "gdpr_closure"}
    if emit is not None:
        emit(SESSIONS_REVOKED_ACTION, payload, key=str(user_id))
    else:
        from stapel_core.comm import emit as emit_action

        emit_action(SESSIONS_REVOKED_ACTION, payload, key=str(user_id))
    return strategy


#: Where the user table that sessions and tokens are issued from lives.
ISSUER_STAPEL_AUTH = "stapel_auth"
#: This project's own, as far as its settings can show.
ISSUER_LOCAL = "local"
#: Another project's, or this one's without anything that says so.
ISSUER_UNCONFIRMED = "unconfirmed"


def issuer_location() -> str:
    """Is the issuer's user table the one a closure deactivates and erases?

    Known with stapel-auth in this project. A host with an issuer of its own is
    recognised by two things together: nothing marks this process as a consumer
    of another issuer (it mirrors users from tokens, applies stapel-auth's user
    projection, or can verify tokens but not sign them), and closing an account
    revokes sessions from here (``SESSION_REVOKER`` or an in-process subscriber;
    or the host has accepted that nothing does).

    The second is asked for because the first is only an absence of evidence.
    """
    from django.apps import apps
    from django.conf import settings

    if apps.is_installed("stapel_auth"):
        return ISSUER_STAPEL_AUTH

    def configured(name):
        return bool(getattr(settings, name, None) or getattr(settings, f"{name}_PATH", None))

    if (
        _core_identity.mirrors_identities()
        or apps.is_installed("stapel_auth.projection")
        or (configured("JWT_PUBLIC_KEY") and not configured("JWT_PRIVATE_KEY"))
    ):
        return ISSUER_UNCONFIRMED

    try:
        _, strategy = _resolve_revoker()
    except Exception:  # an unimportable SESSION_REVOKER is gdpr.E002
        return ISSUER_UNCONFIRMED
    if strategy in ("configured", "comm_inprocess") or (
        strategy == "none" and gdpr_settings.ALLOW_CLOSURE_WITHOUT_SESSION_REVOCATION
    ):
        return ISSUER_LOCAL
    return ISSUER_UNCONFIRMED


def issuer_confirmed() -> bool:
    """False when an erasure here may leave the issuer's user row as it was."""
    return issuer_location() != ISSUER_UNCONFIRMED


#: Identity-bearing fields the anonymize strategy scrubs when the deployment's
#: user model has them. A host that stores personal data in fields of its own
#: erases those through a ``PRIMARY_IDENTITY_ERASURE`` callable or a provider —
#: this list is what the framework user model carries.
# Owned by stapel-core, not restated here. Two copies of "what counts as
# identity" is two answers to "what does erased mean", and they drift the day
# somebody adds a field to one. core creates the mirrored user rows every
# consuming service keeps, so core owns the rule; this module applies it to
# the primary row and core's identity_mirror owner applies it to the copies.
_IDENTITY_FIELDS = _core_identity.IDENTITY_FIELDS

#: Fields whose surviving value proves the erasure did not happen. Checked
#: after every strategy, including a host-supplied one — the defect this
#: guards against is an ``anonymize()`` that quietly does nothing.
_IDENTIFYING_FIELDS = _core_identity.IDENTIFYING_FIELDS


#: What stapel-core's anonymizer writes, field by field and in full: a person can
#: choose a user name that merely starts with the prefix.
_TOMBSTONES = {
    "username": re.compile(rf"{re.escape(_core_identity.TOMBSTONE_PREFIX)}[0-9a-f]{{32}}"),
    "email": re.compile(
        rf"{re.escape(_core_identity.TOMBSTONE_PREFIX)}[0-9a-f]{{32}}"
        rf"{re.escape(_core_identity.TOMBSTONE_EMAIL_SUFFIX)}"
    ),
}


def _identity_snapshot(user) -> dict:
    """The identifying fields of *user* that hold neither nothing nor a tombstone."""
    held = {name: getattr(user, name, None) for name in _IDENTIFYING_FIELDS}
    return {
        name: value for name, value in held.items()
        if value and not (name in _TOMBSTONES and _TOMBSTONES[name].fullmatch(str(value)))
    }


#: The whole user name ``create_anonymous_user`` generates. stapel-core has no
#: predicate for the name, only the flag, and a guest can have chosen another.
_GUEST_USERNAME = re.compile(r"anon_[0-9a-f]{8,32}")


def _is_plain_guest(user) -> bool:
    """A guest with the generated name and no other identity field filled."""
    return (
        getattr(user, "is_anonymous", False) is True
        and _GUEST_USERNAME.fullmatch(str(getattr(user, "username", ""))) is not None
        and not any(
            getattr(user, name, None) for name in _IDENTITY_FIELDS if name != "username"
        )
    )


def find_user(user_id, *, lock: bool = False):
    """The user row, or None. A key that cannot be a user id has no row."""
    users = get_user_model().objects.all()
    try:
        return (users.select_for_update() if lock else users).filter(pk=user_id).first()
    except (ValueError, ValidationError):
        return None


def users_by_key(keys) -> dict:
    """User rows by the subject key that names them, in one query."""
    User = get_user_model()
    ids = {}
    for key in keys:
        try:
            ids[key] = User._meta.pk.to_python(key)
        except (ValueError, ValidationError):
            continue  # not a user id
    rows = User.objects.in_bulk(set(ids.values()))
    return {key: rows[pk] for key, pk in ids.items() if pk in rows}


def activity(user) -> str:
    """``active=... last_login=...`` for an operator who decides on an account.

    An old or empty ``last_login`` does not prove that nobody uses it: it is
    stamped on sign-in, not when a token is refreshed.
    """
    last_login = getattr(user, "last_login", None)
    return (
        f"active={'yes' if user.is_active else 'no'} "
        f"last_login={last_login.isoformat() if last_login else '-'}"
    )


def recorded_placeholders(user_ids) -> dict:
    """What the closures of these accounts left on their rows, by user id."""
    from .models import AccountClosureRequest

    recorded: dict = {}
    for user_id, placeholder in AccountClosureRequest.objects.filter(
        user_id__in=list(user_ids), identity_placeholder__isnull=False,
    ).values_list("user_id", "identity_placeholder"):
        recorded.setdefault(str(user_id), []).append(placeholder)
    return recorded


def _unerased(user, recorded=None) -> dict:
    """Identifying fields of *user* that nothing shows to be erased.

    Erased is: empty, the tombstone of stapel-core, or exactly what a closure
    left there. A plain guest names nobody; one with any other identity field
    filled is an account, held by its user name. *recorded* comes from
    :func:`recorded_placeholders`; without it this account's are read.
    """
    held = _identity_snapshot(user)
    if not held or _is_plain_guest(user):
        return {}
    if recorded is None:
        recorded = recorded_placeholders([user.pk])
    placeholders = recorded.get(str(user.pk), ())
    return {
        name: value for name, value in held.items()
        if not any(p.get(name) == compute_hash(name, str(value)) for p in placeholders)
    }


def not_erased(user, recorded=None) -> list[str]:
    """Names of the fields of *user* that nothing shows to be erased."""
    return list(_unerased(user, recorded))


def unerased_fields(user_id, *, lock: bool = False) -> list[str]:
    """Names of the fields that keep an erasure of this account from completing."""
    user = find_user(user_id, lock=lock)
    return not_erased(user) if user is not None else []


def identity_left(user, recorded=None) -> list[str]:
    """Names of the fields of the *user* row that still identify a person.

    Values that cannot be judged are not among them, see
    :func:`identity_unproven`. Empty for both: the row was erased.
    """
    left = _unerased(user, recorded)
    return [] if left and _is_unproven_placeholder(user, recorded) else list(left)


def identity_unproven(user, recorded=None) -> list[str]:
    """Names of the fields that a strategy of the host probably wrote, in a
    closure by a release that did not record what it left."""
    left = _unerased(user, recorded)
    return list(left) if left and _is_unproven_placeholder(user, recorded) else []


def is_user_on_file(user_id) -> bool:
    """Does this service's user table still name the person behind *user_id*?"""
    user = find_user(user_id)
    return user is not None and bool(identity_left(user))


def is_erased(user_id, *, lock: bool = False) -> bool:
    """Was this account erased, and is it still? Then nothing is left to close
    or to reopen."""
    from .models import AccountClosureRequest

    user = find_user(user_id, lock=lock)
    if user is not None:
        if _TOMBSTONES["username"].fullmatch(str(getattr(user, "username", ""))):
            return True
        if identity_left(user):
            return False
    return AccountClosureRequest.objects.filter(
        user_id=user_id, identity_erased_at__isnull=False,
    ).exists()


def _is_unproven_placeholder(user, recorded=None) -> bool:
    """Did a host's own strategy probably write the values on *user*?

    Only for an account whose closure recorded nothing (before 0.10.2). It is
    still deactivated, and its e-mail and phone are not remembered ones. Without
    an ``identity_erased_at`` nothing shows that a strategy ran: not this case,
    the values count as those of a person.
    """
    from .models import AccountClosureRequest

    if user.is_active or not uses_host_strategy():
        return False
    if recorded is None:
        recorded = recorded_placeholders([user.pk])
    return (
        str(user.pk) not in recorded
        and AccountClosureRequest.objects.filter(
            user_id=user.pk, identity_erased_at__isnull=False,
        ).exists()
        and not _is_remembered(user)
    )


def _is_remembered(user) -> bool:
    """Is the e-mail or phone on *user* one that an erased account had?

    A data owner that reads the row on ``user.deleted`` stores hashes of what the
    erasure left there. Those were made after the identity of their account was
    erased and before it was closed again, and remember nobody.
    """
    from .models import AccountClosureRequest

    def of_a_placeholder(row):
        try:
            closure = AccountClosureRequest.objects.filter(
                user_id=row.user_id_was, initiated_at__lte=row.created_at,
            ).order_by("-initiated_at").first()
        except (ValueError, ValidationError):
            return False  # not a user id
        erased_at = closure.identity_erased_at if closure else None
        return erased_at is not None and erased_at < row.created_at

    return any(not of_a_placeholder(row) for row in _matching_hashes(
        email=getattr(user, "email", None), phone=getattr(user, "phone", None),
    ))


def clear_unproven_placeholder(user_id) -> None:
    """Put the tombstone over values that cannot be judged.

    Before the strategy of the host runs once more: one that writes the same
    values every time would leave the row as it is and prove nothing. The
    account was erased before, so nothing is lost.
    """
    user = find_user(user_id)
    if user is not None and identity_unproven(user):
        _anonymize_identity(user)


def uses_host_strategy() -> bool:
    """Is ``PRIMARY_IDENTITY_ERASURE`` a callable of the host?"""
    strategy = str(gdpr_settings.PRIMARY_IDENTITY_ERASURE or IDENTITY_ANONYMIZE)
    return strategy not in (IDENTITY_ANONYMIZE, IDENTITY_DELETE)


def placeholder_record(user_id) -> dict:
    """What an erasure just left on the row, for ``identity_placeholder``."""
    user = find_user(user_id)
    if user is None:
        return {}
    return {
        name: compute_hash(name, str(value))
        for name, value in _identity_snapshot(user).items()
    }


def _anonymize_identity(user) -> None:
    """Overwrite every identity-bearing field with a tombstone, in place.

    Delegates to :func:`stapel_core.gdpr.identity.anonymize_identity`, which
    is the single implementation. It used to live here and be re-implemented
    there, and the pair was held together by a test comparing two field lists
    — which is a way of noticing drift, not a way of preventing it.

    core owns the rule because core creates the rows it applies to: every
    service that consumes an external identity keeps a mirrored user row, and
    an erasure has to leave the primary row and every mirror of it in the same
    state or "erased" means one thing in the identity service and another
    everywhere else.

    Irreversible on purpose, and the row itself survives — see core's module
    docstring for why deletion is the opt-in strategy rather than the default.
    """
    _core_identity.anonymize_identity(user)


def _spellings(name: str, value) -> set[str]:
    """Forms of an identifying value that are equal for the same person.

    A phone is compared by its digits, as re-registration hashes it, and also as
    the user model rewrites it on ``save()``. So is anything without letters in
    another field: a number moved into the user name is still that number.
    """
    text = str(value).strip()
    forms = {text.casefold()}
    if name == "phone" or not any(c.isalpha() for c in text):
        as_stored = getattr(get_user_model(), "normalize_phone", str)
        for number in (text, as_stored(text)):
            forms.add(_normalize("phone", number).lstrip("+"))
    return forms - {""}


def erase_identity(user_id) -> str:
    """Erase the primary user row. Returns the strategy that ran.

    The other half of the closure defect: providers deleted their adjunct
    tables (sessions, devices, audit rows) while the ``users.User`` row —
    email, phone, username, password hash — stayed exactly where it was, so
    an "erased" account was still a person on file. Nothing in the fleet
    owned that row, so nobody erased it; this module does now.

    Strategies (``STAPEL_GDPR["PRIMARY_IDENTITY_ERASURE"]``):

    * ``anonymize`` (default) — scrub every identity field in place, keep
      the primary key so foreign keys elsewhere stay resolvable;
    * ``delete`` — drop the row, for deployments where nothing references it;
    * a dotted path to ``erase(user) -> None`` for a host with its own
      identity model.

    Whatever ran, the result is verified: if an earlier value survives in any
    identifying field, in whatever spelling, this raises and the row stays as it
    was. A no-op ``anonymize()`` reporting success is precisely the defect being
    closed, so success here is measured, not trusted.
    """
    User = get_user_model()
    user = User.objects.filter(pk=user_id).first()
    if user is None:
        # Already gone (a previous run, or a host that deletes users itself):
        # the post-condition holds, so this counts as erased.
        return "already_erased"

    strategy = str(gdpr_settings.PRIMARY_IDENTITY_ERASURE or IDENTITY_ANONYMIZE)
    before = set().union(*(_spellings(*item) for item in _unerased(user).items()))

    with transaction.atomic():
        if strategy == IDENTITY_ANONYMIZE:
            _anonymize_identity(user)
        elif strategy == IDENTITY_DELETE:
            user.delete()
        else:
            from django.utils.module_loading import import_string

            import_string(strategy)(user)

        after = User.objects.filter(pk=user_id).first()
        survived = [
            name for name, value in (_identity_snapshot(after) if after else {}).items()
            if _spellings(name, value) & before
        ]
        if survived:
            raise RuntimeError(
                f"primary identity of user {user_id} still carries "
                f"{', '.join(survived)} after PRIMARY_IDENTITY_ERASURE="
                f"{strategy!r}: the account was not erased"
            )
    logger.info("GDPR primary identity erased [user=%s strategy=%s]", user_id, strategy)
    return strategy


def access_state(user_id) -> str:
    """Lifecycle state of *user_id* as the server sees it (never a token)."""
    from .models import AccountClosureRequest

    statuses = set(
        AccountClosureRequest.objects.filter(user_id=user_id)
        .exclude(status=AccountClosureRequest.STATUS_CANCELLED)
        .values_list("status", flat=True)
    )
    if AccountClosureRequest.STATUS_DELETED in statuses:
        return ACCESS_DELETED
    if AccountClosureRequest.STATUS_DELETING in statuses:
        return ACCESS_DELETING
    if AccountClosureRequest.STATUS_GRACE in statuses:
        return ACCESS_CLOSING
    return ACCESS_ACTIVE


def is_access_denied(user_id) -> bool:
    """True when the account must be refused regardless of ``is_active``.

    Grace is deliberately *not* denied: the whole point of the grace period
    is that the user can log in and cancel.
    """
    return access_state(user_id) in DENIED_STATES
