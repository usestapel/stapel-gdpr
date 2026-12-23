"""gdpr.W015 / W016 / W020 — seams a host has to wire, said at boot.

W015: without AccountClosureGuardMiddleware an account in its closure grace
period, or being erased, keeps using every endpoint outside this library.
W016: a notification type this library requests that the installed
stapel-notifications does not register is dropped as unknown — the DSAR
acknowledgement among them, while the row says ACKNOWLEDGED.
W020: over a broker, nobody is known to revoke the sessions of a closed account.
E021 / W022 / I023: whose user row a closure erases.
"""
import sys
import types

import pytest
from django.core.checks import ERROR, INFO, WARNING

from stapel_gdpr.checks import (
    CLOSURE_GUARD,
    REQUESTED_NOTIFICATION_TYPES,
    check_closure_guard_wired,
    check_data_owner_registry,
    check_issuer_location,
    check_requested_notification_types,
)


def _ids(results):
    return [r.id for r in results]


def test_w015_fires_without_the_closure_guard(settings):
    settings.MIDDLEWARE = ["django.middleware.common.CommonMiddleware"]
    assert _ids(check_closure_guard_wired()) == ["gdpr.W015"]


def test_w015_is_silent_with_the_closure_guard(settings):
    settings.MIDDLEWARE = ["django.middleware.common.CommonMiddleware", CLOSURE_GUARD]
    assert check_closure_guard_wired() == []


def _fake_notifications(monkeypatch, types_known):
    from django.apps import apps

    routing = types.ModuleType("stapel_notifications.routing")
    routing.registered_types = lambda: sorted(types_known)
    pkg = types.ModuleType("stapel_notifications")
    pkg.routing = routing
    monkeypatch.setitem(sys.modules, "stapel_notifications", pkg)
    monkeypatch.setitem(sys.modules, "stapel_notifications.routing", routing)
    real = apps.is_installed
    monkeypatch.setattr(
        apps, "is_installed",
        lambda name: name == "stapel_notifications" or real(name),
    )


def test_w016_names_the_unregistered_dsar_types(monkeypatch):
    _fake_notifications(monkeypatch, {"gdpr.export_ready", "gdpr.inactivity_warning",
                                      "gdpr.inactivity_closed"})
    results = check_requested_notification_types()
    assert _ids(results) == ["gdpr.W016"]
    assert "gdpr.dsar.received" in results[0].msg
    assert "gdpr.dsar.opened" in results[0].msg


def test_w016_is_silent_when_every_type_is_registered(monkeypatch):
    _fake_notifications(monkeypatch, set(REQUESTED_NOTIFICATION_TYPES))
    assert check_requested_notification_types() == []


def test_w016_is_silent_without_notifications_in_process():
    # This suite does not install stapel-notifications: a fleet whose
    # notifications run elsewhere cannot be asked from here.
    assert check_requested_notification_types() == []


def _revocation_ids():
    return {"gdpr.W005", "gdpr.W020"} & set(_ids(check_data_owner_registry()))


def test_w020_fires_when_only_a_broker_carries_the_revocation(settings):
    settings.STAPEL_COMM = {**settings.STAPEL_COMM, "ACTION_TRANSPORT": "bus"}
    settings.STAPEL_GDPR = {}
    assert _revocation_ids() == {"gdpr.W020"}


def test_w020_is_silent_with_a_revoker(settings):
    settings.STAPEL_COMM = {**settings.STAPEL_COMM, "ACTION_TRANSPORT": "bus"}
    settings.STAPEL_GDPR = {"SESSION_REVOKER": "tests.support.record_revocation"}
    assert _revocation_ids() == set()


def test_w020_is_silent_with_stapel_auth_in_the_project(settings, monkeypatch):
    from django.apps import apps

    services = types.ModuleType("stapel_auth.sessions.services")
    services.SessionService = types.SimpleNamespace(revoke_all=lambda user: None)
    for name in ("stapel_auth", "stapel_auth.sessions"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setitem(sys.modules, "stapel_auth.sessions.services", services)
    real = apps.is_installed
    monkeypatch.setattr(
        apps, "is_installed", lambda name: name == "stapel_auth" or real(name),
    )
    settings.STAPEL_COMM = {**settings.STAPEL_COMM, "ACTION_TRANSPORT": "bus"}
    settings.STAPEL_GDPR = {}
    assert _revocation_ids() == set()


def test_w020_is_not_what_an_unwired_monolith_gets(settings):
    settings.STAPEL_GDPR = {}
    assert _revocation_ids() == {"gdpr.W005"}


def _stapel_auth_installed(monkeypatch, name="stapel_auth"):
    from django.apps import apps

    real = apps.is_installed
    monkeypatch.setattr(apps, "is_installed", lambda app: app == name or real(app))


REVOKER = {"SESSION_REVOKER": "tests.support.record_revocation"}
ACCEPT = "ALLOW_CLOSURE_WITHOUT_ISSUER_ERASURE"


def test_the_issuer_in_the_same_project(settings, monkeypatch):
    _stapel_auth_installed(monkeypatch)
    settings.STAPEL_GDPR = {}
    assert check_issuer_location() == []


def _mirror(settings, monkeypatch):
    settings.JWT_CREATE_USERS_FROM_TOKEN = True


def _projection(settings, monkeypatch):
    _stapel_auth_installed(monkeypatch, "stapel_auth.projection")


def _verify_only(settings, monkeypatch):
    settings.JWT_PUBLIC_KEY, settings.JWT_PRIVATE_KEY = "public", ""


@pytest.mark.parametrize("split", [_mirror, _projection, _verify_only])
def test_a_split_is_an_error_whatever_revokes_sessions(settings, monkeypatch, split):
    """A split may well set SESSION_REVOKER: that does not make the row local."""
    split(settings, monkeypatch)
    settings.STAPEL_GDPR = dict(REVOKER)
    (finding,) = check_issuer_location()
    assert (finding.id, finding.level) == ("gdpr.E021", ERROR)
    for part in ("neither deactivated nor erased", "sessions are not revoked",
                 "can still be reported erased"):
        assert part in finding.msg

    settings.STAPEL_GDPR = {**REVOKER, ACCEPT: True}
    (accepted,) = check_issuer_location()
    assert (accepted.id, accepted.level) == ("gdpr.W022", WARNING)
    assert accepted.msg == finding.msg


@pytest.mark.parametrize("raw", ["ture", "", "2", None])
def test_an_acceptance_that_is_not_understood_is_none(settings, raw):
    settings.JWT_CREATE_USERS_FROM_TOKEN = True
    settings.STAPEL_GDPR = {ACCEPT: raw}
    (finding,) = check_issuer_location()
    assert finding.id == "gdpr.E021" and "is not a boolean" in finding.hint


def test_nothing_known_about_the_issuer_is_an_error(settings):
    settings.STAPEL_GDPR = {}
    assert _ids(check_issuer_location()) == ["gdpr.E021"]
    settings.STAPEL_COMM = {**settings.STAPEL_COMM, "ACTION_TRANSPORT": "bus"}
    assert _ids(check_issuer_location()) == ["gdpr.E021"]


@pytest.mark.parametrize("conf", [
    REVOKER, {"ALLOW_CLOSURE_WITHOUT_SESSION_REVOCATION": True},
])
def test_an_own_issuer_passes_without_accepting_anything(settings, conf):
    settings.STAPEL_GDPR = conf
    (finding,) = check_issuer_location()
    assert (finding.id, finding.level) == ("gdpr.I023", INFO)

    # One that signs its own RS256 tokens as well.
    settings.JWT_PUBLIC_KEY, settings.JWT_PRIVATE_KEY = "public", "private"
    assert _ids(check_issuer_location()) == ["gdpr.I023"]


def test_all_checks_are_registered():
    from django.core.checks import registry

    names = {c.__name__ for c in registry.registry.registered_checks}
    assert {"check_closure_guard_wired", "check_requested_notification_types",
            "check_issuer_location"} <= names
