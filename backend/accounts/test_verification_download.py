"""Verification documents are private and admin-only."""

import shutil
import tempfile

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from .models import CompanyProfile, CompanyVerificationDocument, User


class VerificationDocumentDownloadTests(TestCase):
    def setUp(self):
        self.media_dir = tempfile.mkdtemp()
        self.override = override_settings(MEDIA_ROOT=self.media_dir)
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.addCleanup(shutil.rmtree, self.media_dir, ignore_errors=True)

        self.admin = User.objects.create_user(
            email="admin@example.com", password="pass12345", is_staff=True
        )
        self.owner = User.objects.create_user(
            email="owner-docs@example.com", password="pass12345"
        )
        self.company = CompanyProfile.objects.create(
            user=self.owner,
            organisation_name="Docs Co",
            classification="private",
            country="IN",
            cin_number="CIN-DOCS",
        )
        self.document = CompanyVerificationDocument.objects.create(
            company=self.company,
            file=SimpleUploadedFile("kyc.pdf", b"%PDF-1.4 test", content_type="application/pdf"),
        )
        self.client = APIClient()

    def test_queue_serializes_protected_download_url_not_storage_url(self):
        self.client.force_authenticate(user=self.admin)
        response = self.client.get("/api/auth/admin/verification-queue/")

        self.assertEqual(response.status_code, 200)
        uploaded = response.data["requests"][0]["documents"][0]
        self.assertTrue(
            uploaded["file"].endswith(
                f"/api/auth/admin/verification-documents/{self.document.pk}/download/"
            )
        )
        self.assertNotIn("/object/public/", uploaded["file"])

    def test_anonymous_cannot_download(self):
        response = self.client.get(
            f"/api/auth/admin/verification-documents/{self.document.pk}/download/"
        )
        self.assertIn(response.status_code, (401, 403))

    def test_regular_user_cannot_download(self):
        self.client.force_authenticate(user=self.owner)
        response = self.client.get(
            f"/api/auth/admin/verification-documents/{self.document.pk}/download/"
        )
        self.assertEqual(response.status_code, 403)

    def test_admin_can_download_file_contents(self):
        self.client.force_authenticate(user=self.admin)
        response = self.client.get(
            f"/api/auth/admin/verification-documents/{self.document.pk}/download/"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), b"%PDF-1.4 test")
        self.assertEqual(response["Content-Type"], "application/pdf")
