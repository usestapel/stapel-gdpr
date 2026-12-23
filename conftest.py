import tempfile
import uuid


def pytest_configure(config):
    from django.conf import settings

    from stapel_core.testing import BASE_REST_FRAMEWORK, test_database

    if not settings.configured:
        settings.configure(
            SECRET_KEY="test-secret-key-not-for-production",
            INSTALLED_APPS=[
                "django.contrib.contenttypes",
                "django.contrib.auth",
                "django.contrib.sessions",
                "django.contrib.messages",
                "django.contrib.admin",  # so stapel_gdpr.admin is importable/testable
                # CommonDjangoConfig ships the stapel_core management commands
                # (generate_error_keys, used by the docs/errors.json drift gate).
                "stapel_core.django.apps.CommonDjangoConfig",
                "stapel_core.django.users",
                "stapel_core.django.outbox",  # tests/test_erasure_outbox.py
                "rest_framework",
                "stapel_gdpr",
            ],
            AUTH_USER_MODEL="users.User",
            # SQLite in memory, or the server STAPEL_TEST_DATABASE_URL names.
            DATABASES={"default": test_database()},
            DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
            USE_TZ=True,
            APPEND_SLASH=False,
            ROOT_URLCONF="tests.urls",
            MEDIA_ROOT=tempfile.mkdtemp(prefix="gdpr-tests-"),
            CACHES={
                "default": {
                    "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                }
            },
            # In-memory bus — no Kafka/Redis broker needed
            STAPEL_BUS_BACKEND="stapel_core.bus.backends.memory.MemoryBus",
            # Synchronous in-process comm — no outbox tables / relay needed
            STAPEL_COMM={
                "OUTBOX_ENABLED": False,
                "ACTION_TRANSPORT": "inprocess",
            },
            MIDDLEWARE=[
                "django.middleware.common.CommonMiddleware",
                "stapel_core.django.jwt.middleware.ServiceAPIKeyMiddleware",
            ],
            SERVICE_API_KEY="test-service-key",
            FRONTEND_URL="https://app.example.com",
            # A deployment that wired the seams the library fails closed on;
            # tests that want the unwired behavior override this explicitly.
            STAPEL_GDPR={"SESSION_REVOKER": "tests.support.record_revocation"},
            # Skip migrations — create tables directly from models
            MIGRATION_MODULES={
                # users has foreign keys into these two: on a server the tables
                # must be created in the same pass.
                "contenttypes": None,
                "auth": None,
                "users": None,
                "stapel_outbox": None,
                "gdpr": None,
            },
            # A harness that writes its own settings must still carry core's
            # exception handler, or DRF's default takes over and every refusal
            # no view code raises — 401/403 from authenticators and permission
            # classes, 404 from get_object_or_404, 405/406/415 from dispatch,
            # 429 from a throttle — answers a bare {"detail": ...} instead of
            # the fleet envelope (stapel_core.error_envelope.W001). Only this
            # one key: the rest of DRF's defaults stay as the suite had them.
            # Read off core's own test preset, never re-typed here.
            REST_FRAMEWORK={
                "EXCEPTION_HANDLER": BASE_REST_FRAMEWORK["EXCEPTION_HANDLER"],
            },
        )
        import django

        django.setup()

    # Run celery tasks inline (.delay executes synchronously)
    from celery import Celery

    celery_app = Celery("stapel-gdpr-tests")
    celery_app.conf.update(
        task_always_eager=True,
        task_eager_propagates=True,
        broker_url="memory://",
        result_backend="cache+memory://",
    )
    celery_app.set_default()


import os  # noqa: E402

import pytest  # noqa: E402

#: The skip reason of every PostgreSQL-only test, as in stapel-core's suite.
POSTGRES_ONLY_REASON = "needs a real PostgreSQL"


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """With STAPEL_TEST_DATABASE_URL set, a PostgreSQL-only test that skips
    is a failure: the PostgreSQL job cannot go green by not running them."""
    outcome = yield
    report = outcome.get_result()
    if not report.skipped or not os.environ.get("STAPEL_TEST_DATABASE_URL"):
        return
    longrepr = report.longrepr
    reason = longrepr[2] if isinstance(longrepr, tuple) and len(longrepr) == 3 else str(longrepr)
    if POSTGRES_ONLY_REASON in str(reason):
        report.outcome = "failed"
        report.longrepr = (
            "a PostgreSQL-only test was skipped although STAPEL_TEST_DATABASE_URL "
            f"is set: {reason}"
        )


@pytest.fixture
def user(db):
    from django.contrib.auth import get_user_model

    User = get_user_model()
    u = User.objects.create_user(
        username=f"u-{uuid.uuid4().hex[:8]}",
        email=f"{uuid.uuid4().hex[:8]}@example.com",
        password="testpass-1234",
    )
    return u


@pytest.fixture
def guest(db):
    """A guest session's user — a real row, and ``is_authenticated`` is True.

    The distinction this fixture exists for: ``AnonymousUser`` fails
    ``IsAuthenticated``, a guest passes it. A test that only exercises the
    former proves nothing about a deployment with ``AUTH_ANONYMOUS`` on.
    """
    from django.contrib.auth import get_user_model

    return get_user_model().create_anonymous_user()


@pytest.fixture
def api_client():
    from rest_framework.test import APIClient

    return APIClient()


@pytest.fixture
def authed_client(api_client, user):
    api_client.force_authenticate(user=user)
    return api_client


@pytest.fixture
def guest_client(guest):
    from rest_framework.test import APIClient

    client = APIClient()
    client.force_authenticate(user=guest)
    return client


@pytest.fixture
def fake_provider(settings):
    """Register an in-process GDPR provider for the duration of a test.

    Declares it as a data owner too: a provider the registry does not know
    about now blocks erasure completeness on purpose, and a fixture that
    skipped the declaration would be testing a misconfigured deployment.
    """
    from stapel_core.gdpr import GDPRProvider, gdpr_registry

    from tests.support import gdpr_conf

    settings.STAPEL_GDPR = gdpr_conf(
        DATA_OWNERS=["fake"], DATA_OWNERS_VERSION="test-registry-1",
    )

    class FakeProvider(GDPRProvider):
        section = "fake"

        def __init__(self):
            self.exported = []
            self.deleted = []
            self.anonymized = []
            self.fail_delete = False

        def export(self, user_id):
            self.exported.append(str(user_id))
            return {"user_id": str(user_id), "items": [1, 2, 3]}

        def delete(self, user_id):
            if self.fail_delete:
                raise RuntimeError("boom")
            self.deleted.append(str(user_id))

        def anonymize(self, user_id):
            self.anonymized.append(str(user_id))

    provider = FakeProvider()
    gdpr_registry.register(provider)
    yield provider
    gdpr_registry._providers.remove(provider)
