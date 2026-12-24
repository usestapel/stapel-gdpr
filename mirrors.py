"""Identity mirrors: whose receipt proves that a copied user row was erased.

A service that consumes another service's users keeps a copy of each user row.
stapel-core registers that copy as the data owner ``identity_mirror:<service>``
(stapel-core 0.79 and 0.80: ``identity_mirror``, one name for every service).
One :class:`~stapel_gdpr.models.ErasurePart` under a name several services
share cannot be closed by one of them, so receipts are counted per service.

**Who sent a receipt.** The service in the owner name. When the name carries
none, the ``service`` of the event envelope (``STAPEL_COMM["SERVICE"]``, else
``SERVICE_NAME``, of the sender). When that is empty too, the sender is unknown
and the receipt closes nothing.

**Names that several services share.** The bare ``identity_mirror``, and
``identity_mirror:<app label of the user model>``: that is what stapel-core
falls back to in *every* service without ``STAPEL_SERVICE_NAME`` and
``SERVICE_NAME``. A service really called that is listed in
``IDENTITY_MIRRORS``, which makes the name its own.

**Services nobody declared.** One that is known to keep copies and has no
declared owner puts a :class:`~stapel_gdpr.models.MirrorHold` on every account
erasure; :func:`refresh_holds` has the rules.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from stapel_core.gdpr.identity import OWNER_PREFIX

from .conf import gdpr_settings
from .owners import SUBJECT_ACCOUNT, DataOwner, RegistryReport

logger = logging.getLogger(__name__)

__all__ = [
    "alive_names",
    "awaited_services",
    "covered_services",
    "declared_services",
    "hold",
    "is_mirror",
    "is_shared",
    "mirror_owners",
    "owner_label",
    "problems",
    "refresh_holds",
    "sender_of",
    "service_in",
    "undeclared_mirrors",
]


def slug(name) -> str:
    """A service name the way stapel-core writes it into the owner name."""
    return str(name or "").strip().lower().replace(" ", "-").replace("_", "-")


def declared_services() -> tuple[str, ...]:
    """``STAPEL_GDPR["IDENTITY_MIRRORS"]``: services that keep identity copies."""
    raw = gdpr_settings.IDENTITY_MIRRORS or []
    if isinstance(raw, str):
        raw = raw.split(",")
    return tuple(dict.fromkeys(s for s in map(slug, raw) if s))


def is_mirror(owner: str) -> bool:
    return owner == OWNER_PREFIX or owner.startswith(f"{OWNER_PREFIX}:")


def _fallback_service() -> str:
    from django.contrib.auth import get_user_model

    return slug(get_user_model()._meta.app_config.label)


def service_in(owner: str) -> str:
    """The one service *owner* names, or ``""`` for a shared name."""
    service = slug(owner.partition(":")[2])
    if service == _fallback_service() and service not in declared_services():
        return ""
    return service


def is_shared(owner: str) -> bool:
    return is_mirror(owner) and not service_in(owner)


def sender_of(owner: str, envelope_service: str = "") -> str:
    """The service that sent a receipt or an alive answer; ``""`` if unknown."""
    return service_in(owner) or slug(envelope_service)


def owner_label(service: str) -> str:
    """How *service* is named to an operator: the owner name to declare."""
    return f"{OWNER_PREFIX}:{service}" if service else f"{OWNER_PREFIX} (service not named)"


def mirror_owners(registry: RegistryReport) -> tuple[DataOwner, ...]:
    return tuple(o for o in registry.owners_for(SUBJECT_ACCOUNT) if is_mirror(o.name))


def _own_name_services(registry: RegistryReport) -> set[str]:
    return {service_in(o.name) for o in mirror_owners(registry)} - {""}


def _shared_declared(registry: RegistryReport) -> bool:
    return any(is_shared(o.name) for o in mirror_owners(registry))


def awaited_services(owner: str, registry: RegistryReport) -> tuple[str, ...]:
    """Services that must each answer before *owner*'s part is done.

    Empty for a shared name nobody listed the services of: it cannot be done.
    A shared name that has left the registry (the host moved to one name per
    service while the request was open) waits for the services that replaced it.
    """
    service = service_in(owner)
    if service:
        return (service,)
    awaited = set(declared_services())
    if registry.owner(owner) is None:
        awaited |= _own_name_services(registry)
    return tuple(sorted(awaited))


def covered_services(registry: RegistryReport) -> set[str]:
    """Services some declared owner waits for. ``""`` stands for an unnamed
    sender, which only a declared shared name accounts for."""
    covered = _own_name_services(registry)
    if _shared_declared(registry):
        covered |= {*declared_services(), ""}
    return covered


def alive_since():
    """How recent an alive answer must be to count as a running mirror."""
    from django.utils import timezone

    return timezone.now() - timedelta(
        hours=float(gdpr_settings.OWNER_ALIVE_MAX_AGE_HOURS or 48),
    )


def alive_names(registry: RegistryReport, *, opened_at=None, using=None) -> set[str]:
    """Mirror owner names that answered the probe recently.

    For a request opened at *opened_at*, also those that answered since, under
    the present inventory: no answer ages out while the request waits.

    An answer under a shared name does not say who sent it. Once every service
    in ``IDENTITY_MIRRORS`` is declared, one stored under another
    ``DATA_OWNERS_VERSION`` is taken for a service that has its own name now. A
    service that still has none answers the next probe under the present one.
    """
    from django.db.models import Q

    from .models import DataOwnerHealth

    recent = Q(last_alive_at__gte=alive_since())
    if opened_at is not None:
        recent |= Q(last_alive_at__gte=opened_at, registry_version=registry.version)
    listed = set(declared_services())
    all_named = bool(listed) and listed <= covered_services(registry)
    return {
        owner for owner, version in DataOwnerHealth.objects.using(using).filter(
            recent, owner__startswith=OWNER_PREFIX,
        ).values_list("owner", "registry_version")
        if is_mirror(owner) and not (
            all_named and is_shared(owner) and version != registry.version
        )
    }


def undeclared_mirrors(registry: RegistryReport, *, opened_at=None) -> dict[str, str]:
    """Services known to mirror identities that no declared owner waits for,
    each with how it is known (a ``MirrorHold`` reason).

    Known from the host (``IDENTITY_MIRRORS``), from the mirror registered in
    this process, and from ``gdpr.owner.alive`` answers. A service that is in
    none of them cannot be known here.
    """
    from stapel_core.gdpr import registered_gdpr_owners

    from .models import MirrorHold

    known = {service_in(o): MirrorHold.REASON_ALIVE
             for o in alive_names(registry, opened_at=opened_at)}
    known |= {service_in(o): MirrorHold.REASON_REGISTERED
              for o in registered_gdpr_owners() if is_mirror(o)}
    known |= dict.fromkeys(declared_services(), MirrorHold.REASON_LISTED)
    covered = covered_services(registry)
    return {service: reason for service, reason in known.items() if service not in covered}


def _unproven(request, registry: RegistryReport) -> dict[str, str]:
    """Undeclared services whose copy this request has no receipt for."""
    known = undeclared_mirrors(registry, opened_at=request.requested_at)
    if known:
        confirmed = confirmed_services(request)
        known = {s: reason for s, reason in known.items() if s not in confirmed}
    return known


def hold(request, registry: RegistryReport, services: dict[str, str]) -> None:
    """Keep *request* from being reported complete because of *services*."""
    from .models import MirrorHold

    MirrorHold.objects.bulk_create([
        MirrorHold(
            request=request, service=service[:128], reason=reason,
            registry_version=registry.version,
        )
        for service, reason in services.items()
    ], ignore_conflicts=True)


def refresh_holds(request, registry: RegistryReport) -> None:
    """Release the holds that are over and take the ones that are due.

    The caller holds the request's row lock. The hold of a service with a name
    ends when it is a declared owner and its receipt is here. No receipt can be
    attributed to a sender without a name, so that hold ends when
    ``DATA_OWNERS_VERSION`` is another than the one it was taken under; the
    request is then judged by the present inventory, which may hold it again.
    Nothing else ends one, in particular neither time nor asking again.
    """
    held = list(request.mirror_holds.all())
    if held:
        proven = covered_services(registry) & confirmed_services(request)
        over = [h for h in held
                if h.service in proven
                or not h.service and h.registry_version != registry.version]
        for ended in over:
            logger.info(
                "GDPR erasure hold released [correlation=%s owner=%s reason=%s version=%s -> %s]",
                request.correlation_id, owner_label(ended.service), ended.reason,
                ended.registry_version or "-", registry.version or "-",
            )
        if over:
            request.mirror_holds.filter(pk__in=[h.pk for h in over]).delete()
    hold(request, registry, _unproven(request, registry))


def confirmed_services(request) -> set[str]:
    """Services whose own receipt this request holds."""
    from .models import ErasurePart

    confirmed = set(request.mirror_receipts.values_list("service", flat=True))
    confirmed |= {
        service_in(owner) for owner in request.parts.filter(
            state=ErasurePart.STATE_DONE, owner__startswith=OWNER_PREFIX,
        ).values_list("owner", flat=True) if is_mirror(owner)
    }
    return confirmed - {""}


def undeclared_for(request, registry: RegistryReport) -> list[str]:
    """Owner names missing from the inventory, as this request sees them.

    For a completed request only its holds count: a service added to the fleet
    later says nothing about an erasure that is over.
    """
    if request.subject_type != SUBJECT_ACCOUNT:
        return []
    services = set(request.mirror_holds.values_list("service", flat=True))
    if request.state != request.STATE_DELETED:
        services |= set(_unproven(request, registry))
    return sorted(owner_label(s) for s in services)


def unanswerable_for(request, registry: RegistryReport) -> list[str]:
    """Open shared parts whose services are not listed anywhere."""
    return [
        part.owner for part in _open_shared_parts(request)
        if not awaited_services(part.owner, registry)
    ]


def _open_shared_parts(request) -> list:
    from .models import ErasurePart

    if request.subject_type != SUBJECT_ACCOUNT:
        return []
    return [
        part for part in request.parts.exclude(state=ErasurePart.STATE_DONE)
        if is_shared(part.owner)
    ]


def blockers(request, registry: RegistryReport) -> list[str]:
    """Reasons that waiting longer will not remove."""
    found = [
        f'{owner}: several services can share this name and '
        'STAPEL_GDPR["IDENTITY_MIRRORS"] does not list them'
        for owner in unanswerable_for(request, registry)
    ]
    undeclared = undeclared_for(request, registry)
    if undeclared:
        found.append(
            "services keep identity copies but are not declared in "
            'STAPEL_GDPR["DATA_OWNERS"] (after correcting it, change '
            f'DATA_OWNERS_VERSION): {", ".join(undeclared)}'
        )
    return found


def problems(request) -> list[str]:
    """Why the identity copies are not all proven erased, for the report."""
    from .owners import data_owner_report

    if request.subject_type != SUBJECT_ACCOUNT:
        return []
    registry = data_owner_report()
    found = blockers(request, registry)
    confirmed = confirmed_services(request)
    for part in _open_shared_parts(request):
        missing = [s for s in awaited_services(part.owner, registry) if s not in confirmed]
        if missing:
            found.append(f'{part.owner}: no receipt from {", ".join(missing)}')
        if request.mirror_receipts.filter(owner=part.owner, service="").exists():
            found.append(f"{part.owner}: a receipt does not say which service sent it")
    return found
