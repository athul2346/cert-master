"""Deployment settings for Postgres, local storage and shared cache."""

import os
import subprocess
import sys

from django.test import SimpleTestCase

_PRINT = (
    "import django; django.setup(); from django.conf import settings; "
    "db = settings.DATABASES['default']; "
    "print("
    "settings.STORAGE_BACKEND, "
    "settings.STORAGES['default']['BACKEND'], "
    "settings.STORAGES['staticfiles']['BACKEND'], "
    "settings.CACHES['default']['BACKEND'], "
    "db['HOST'], db['PORT'], "
    "(db.get('OPTIONS') or {}).get('sslmode', '')"
    ")"
)

_STRIPPED = {
    "DEBUG",
    "SECRET_KEY",
    "STORAGE_BACKEND",
    "SUPABASE_URL",
    "SUPABASE_KEY",
    "DATABASE_URL",
    "DB_SSLMODE",
    "POSTGRES_DB",
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "POSTGRES_HOST",
    "POSTGRES_PORT",
}


class DeploymentSettingsTests(SimpleTestCase):
    def _boot(self, expected_output=None, **overrides):
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in _STRIPPED
        }
        env["DJANGO_SETTINGS_MODULE"] = "backend.settings"
        env["EMAIL_PROVIDER"] = "smtp"
        env["EMAIL_HOST"] = "smtp.example.com"
        env["DEBUG"] = "false"
        env["SECRET_KEY"] = "unit-test-secret-key-not-real"
        env.update(overrides)
        result = subprocess.run(
            [sys.executable, "-c", _PRINT],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if expected_output is None:
            return result
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip().split(" ", expected_output)

    def test_local_disk_and_database_cache_are_the_production_defaults(self):
        result = self._boot()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.strip().split(" "),
            [
                "local",
                "django.core.files.storage.FileSystemStorage",
                "django.contrib.staticfiles.storage.StaticFilesStorage",
                "django.core.cache.backends.db.DatabaseCache",
                "db",
                "5432",
                "prefer",
            ],
        )

    def test_postgres_connection_is_env_driven(self):
        result = self._boot(
            POSTGRES_HOST="postgres.internal",
            POSTGRES_PORT="6543",
            DB_SSLMODE="require",
            STORAGE_BACKEND="local",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        fields = result.stdout.strip().split(" ")
        self.assertEqual(fields[4:], ["postgres.internal", "6543", "require"])

    def test_database_url_defaults_to_require_ssl_but_can_override(self):
        result = self._boot(
            DATABASE_URL="postgres://u:p@db.example.com:5432/cert",
            STORAGE_BACKEND="local",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip().split(" ")[-1], "require")

        result = self._boot(
            DATABASE_URL="postgres://u:p@db.example.com:5432/cert",
            DB_SSLMODE="disable",
            STORAGE_BACKEND="local",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip().split(" ")[-1], "disable")

    def test_supabase_storage_requires_credentials(self):
        result = self._boot(STORAGE_BACKEND="supabase")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SUPABASE_URL", result.stderr)

    def test_invalid_storage_backend_refuses_to_boot(self):
        result = self._boot(STORAGE_BACKEND="s3")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("STORAGE_BACKEND", result.stderr)
