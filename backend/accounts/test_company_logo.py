"""Organisation logo and the details of the Profile page."""

import io
import os
import shutil
import tempfile
from unittest.mock import patch
from urllib.parse import urlparse

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from PIL import Image
from rest_framework.test import APIClient

from documents.models import CompanyDocument

from .models import CompanyProfile, CompanyVerificationDocument, User

URL = "/api/auth/company/logo/"


# An image file as the app would upload it.
def picture(size=(300, 200), fmt="PNG", name="logo.png", color=(200, 30, 30)):
    output = io.BytesIO()
    Image.new("RGB", size, color).save(output, format=fmt)
    return SimpleUploadedFile(name, output.getvalue(), content_type="image/png")


class ProfileMixin:
    def setUp(self):
        # Logos go to a temporary folder, not the real media folder.
        self.media_dir = tempfile.mkdtemp()
        override = override_settings(MEDIA_ROOT=self.media_dir)
        override.enable()
        self.addCleanup(shutil.rmtree, self.media_dir, ignore_errors=True)
        self.addCleanup(override.disable)
        self.user, self.company = self.make_company("one")
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def make_company(self, name, status=CompanyProfile.STATUS_ACTIVE):
        user = User.objects.create_user(
            email=f"{name}@example.com", password="pass12345", email_verified=True
        )
        company = CompanyProfile.objects.create(
            user=user,
            organisation_name=f"{name} Ltd",
            classification="private",
            country="India",
            location="Kochi",
            cin_number=f"CIN-{name}",
            company_url="https://example.com",
            entity_type="Enterprise",
            status=status,
        )
        return user, company

    def files(self):
        folder = os.path.join(self.media_dir, "company_logos")
        return os.listdir(folder) if os.path.isdir(folder) else []

    def upload(self, file=None):
        return self.client.post(URL, {"logo": file or picture()}, format="multipart")


class CompanyLogoTests(ProfileMixin, TestCase):
    def test_upload_returns_a_public_address_of_a_clean_png(self):
        response = self.upload(picture((2000, 1000), "JPEG", "../../evil.php"))
        self.assertEqual(response.status_code, 200)
        url = response.data["company_logo"]
        self.assertTrue(url.startswith("http://testserver/api/auth/company/logo/"))
        self.assertNotIn("evil", url)

        # Anyone can load it, as on the verification page.
        served = APIClient().get(urlparse(url).path)
        self.assertEqual(served.status_code, 200)
        self.assertEqual(served["Content-Type"], "image/png")
        image = Image.open(io.BytesIO(b"".join(served.streaming_content)))
        self.assertEqual((image.format, image.size), ("PNG", (512, 256)))

    def test_webp_is_accepted(self):
        self.assertEqual(self.upload(picture(fmt="WEBP")).status_code, 200)

    def test_files_that_are_not_allowed(self):
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
        cut_off = picture().read()[:60]
        bad = [
            SimpleUploadedFile("a.png", svg, content_type="image/png"),
            SimpleUploadedFile("a.png", b"not an image", content_type="image/png"),
            SimpleUploadedFile("a.png", cut_off, content_type="image/png"),
            picture(fmt="GIF"),
        ]
        for file in bad:
            response = self.upload(file)
            self.assertEqual(response.status_code, 400)
            self.assertIn("PNG", response.data["detail"])
        self.assertEqual(self.client.post(URL, {}, format="multipart").status_code, 400)
        self.assertEqual(self.files(), [])

    def test_size_limits(self):
        with override_settings(COMPANY_LOGO_MAX_BYTES=100):
            self.assertIn("larger", self.upload().data["detail"])
        with patch("accounts.company_logo.MAX_PIXELS", 100):
            self.assertIn("pixels", self.upload().data["detail"])

    def test_bad_upload_keeps_the_current_logo(self):
        self.upload()
        before = self.files()
        self.upload(SimpleUploadedFile("a.png", b"x", content_type="image/png"))
        self.assertEqual(self.files(), before)

    def test_replacing_and_removing_delete_the_old_file(self):
        first = self.upload().data["company_logo"]
        second = self.upload(picture(color=(1, 2, 3))).data["company_logo"]
        self.assertNotEqual(first, second)
        self.assertEqual(len(self.files()), 1)
        self.assertEqual(APIClient().get(urlparse(first).path).status_code, 404)

        self.assertEqual(self.client.delete(URL).status_code, 204)
        self.assertEqual(self.client.delete(URL).status_code, 204)  # nothing left
        self.assertEqual(self.files(), [])
        self.assertEqual(APIClient().get(urlparse(second).path).status_code, 404)

    def test_only_an_active_organisation_can_change_its_own_logo(self):
        self.upload()
        other_user, other = self.make_company("two")
        other_client = APIClient()
        other_client.force_authenticate(other_user)
        self.assertEqual(other_client.delete(URL).status_code, 204)
        self.company.refresh_from_db()
        self.assertTrue(self.company.logo)

        self.assertIn(APIClient().post(URL, {"logo": picture()}).status_code, (401, 403))
        suspended, _ = self.make_company("three", CompanyProfile.STATUS_SUSPENDED)
        other_client.force_authenticate(suspended)
        self.assertEqual(other_client.post(URL, {"logo": picture()}).status_code, 403)
        staff = User.objects.create_user(email="s@example.com", password="x", is_staff=True)
        other_client.force_authenticate(staff)
        self.assertEqual(other_client.post(URL, {"logo": picture()}).status_code, 403)

    def test_upload_needs_the_csrf_token(self):
        client = APIClient(enforce_csrf_checks=True)
        client.force_login(self.user)
        self.assertEqual(client.post(URL, {"logo": picture()}).status_code, 403)

    def test_private_documents_cannot_be_reached(self):
        document = CompanyVerificationDocument.objects.create(
            company=self.company, file=SimpleUploadedFile("kyc.png", b"secret")
        )
        for name in ("kyc.png", f"../{document.file.name}", "%2e%2e/verification_docs/kyc.png"):
            self.assertEqual(APIClient().get(f"{URL}{name}").status_code, 404)

    def test_missing_file_is_a_404(self):
        url = self.upload().data["company_logo"]
        shutil.rmtree(os.path.join(self.media_dir, "company_logos"))
        self.assertEqual(APIClient().get(urlparse(url).path).status_code, 404)


class ProfileDetailsTests(ProfileMixin, TestCase):
    def _login(self, email):
        return APIClient().post(
            "/api/auth/login/", {"email": email, "password": "pass12345"}, format="json"
        )

    def test_login_keeps_its_old_reply_and_adds_the_details(self):
        self.upload()
        reply = self._login("one@example.com").data
        # What login returned before.
        self.assertEqual(
            {key: reply[key] for key in reply if key not in ("user", "organisation")},
            {
                "message": "Login successful",
                "email": "one@example.com",
                "is_staff": False,
                "is_superuser": False,
                "role": "company",
                "company_details": {
                    "id": self.company.id,
                    "organisation_name": "one Ltd",
                    "status": "ACTIVE",
                    "entity_type": "Enterprise",
                },
            },
        )
        self.assertEqual(reply["user"]["email"], "one@example.com")
        organisation = reply["organisation"]
        self.assertEqual(organisation["cin_number"], "CIN-one")
        self.assertEqual(organisation["location"], "Kochi")
        self.assertIn("/api/auth/company/logo/", organisation["company_logo"])

    def test_me_returns_the_same_details(self):
        reply = self._login("one@example.com").data
        me = self.client.get("/api/auth/me/")
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.data["user"], reply["user"])
        self.assertEqual(me.data["organisation"], reply["organisation"])
        self.assertIsNone(me.data["organisation"]["company_logo"])
        self.assertIn(APIClient().get("/api/auth/me/").status_code, (401, 403))

    def test_admin_without_organisation_can_sign_in(self):
        User.objects.create_user(
            email="admin@example.com", password="pass12345", is_staff=True, email_verified=True
        )
        reply = self._login("admin@example.com")
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(reply.data["user"]["role"], "Admin")
        self.assertIsNone(reply.data["organisation"])

    def test_verification_page_gets_the_logo(self):
        document = CompanyDocument.objects.create(
            company=self.company, recipient="Ann", never_expires=True, status="ACTIVE"
        )
        path = f"/api/verify-qr/{document.uuid}/"
        self.assertIsNone(APIClient().get(path).data["company_logo"])
        url = self.upload().data["company_logo"]
        reply = APIClient().get(path).data
        self.assertEqual(reply["company_logo"], url)
        self.assertEqual(
            set(reply),
            {"verified", "company", "company_logo", "document_type", "recipient",
             "issued_date", "expiry_date", "fields",
             # Code printed on the document.
             "verification_code"},
        )
