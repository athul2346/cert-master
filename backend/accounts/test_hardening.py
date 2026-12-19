import datetime

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from rest_framework.test import APIClient

from accounts.models import CompanyProfile, CompanyVerificationDocument, User
from documents.models import DocumentTemplate, DocumentType

SIGNUP = {
    "email": "new@example.com",
    "password": "a-Strong-pass-9137",
    "organisation_name": "New Co",
    "classification": "private",
    "country": "IN",
    "cin_number": "CIN-NEW-1",
    "company_url": "https://new.example.com",
}


def make_company(email="co@example.com", cin="CIN1", status="ACTIVE"):
    user = User.objects.create_user(email, "pw-Strong-1234", email_verified=True)
    company = CompanyProfile.objects.create(
        user=user,
        organisation_name="Co",
        classification="private",
        country="IN",
        cin_number=cin,
        company_url="https://co.example.com",
        status=status,
    )
    return user, company


class ActiveCompanyPermissionTests(TestCase):
    def test_suspended_company_with_open_session_is_blocked(self):
        user, company = make_company()
        client = APIClient()
        client.force_login(user)
        self.assertEqual(client.get("/api/documents/list/").status_code, 200)

        company.status = "SUSPENDED"
        company.save()
        self.assertEqual(client.get("/api/documents/list/").status_code, 403)

    def test_staff_without_company_gets_403_not_500(self):
        admin = User.objects.create_superuser("adm@example.com", "pw-Strong-1234")
        client = APIClient()
        client.force_login(admin)
        for url in ("/api/documents/list/", "/api/document-types/"):
            self.assertEqual(client.get(url).status_code, 403)


class VerificationUploadTests(TestCase):
    def post(self, files):
        data = dict(SIGNUP)
        data["documents"] = files
        return APIClient().post("/api/auth/signup/", data, format="multipart")

    def test_html_upload_rejected_and_no_account_created(self):
        evil = SimpleUploadedFile("evil.html", b"<script>alert(1)</script>")
        r = self.post([evil])
        self.assertEqual(r.status_code, 400)
        self.assertFalse(User.objects.filter(email=SIGNUP["email"]).exists())

    def test_wrong_header_rejected(self):
        fake = SimpleUploadedFile("a.pdf", b"<html>not a pdf</html>")
        self.assertEqual(self.post([fake]).status_code, 400)

    def test_valid_pdf_accepted(self):
        pdf = SimpleUploadedFile("kyc.pdf", b"%PDF-1.4 test")
        self.assertEqual(self.post([pdf]).status_code, 201)

    def test_too_many_files_rejected(self):
        files = [SimpleUploadedFile(f"{i}.pdf", b"%PDF-1.4") for i in range(6)]
        self.assertEqual(self.post(files).status_code, 400)

    def test_download_is_attachment_with_sandbox_csp(self):
        _, company = make_company("c2@example.com", "CIN2", "PENDING")
        doc = CompanyVerificationDocument.objects.create(
            company=company, file=SimpleUploadedFile("k.pdf", b"%PDF-1.4")
        )
        admin = User.objects.create_superuser("adm2@example.com", "pw-Strong-1234")
        client = APIClient()
        client.force_login(admin)
        r = client.get(f"/api/auth/admin/verification-documents/{doc.pk}/download/")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r["Content-Disposition"].startswith("attachment"))
        self.assertIn("sandbox", r["Content-Security-Policy"])


class SignupPasswordTests(TestCase):
    def test_common_numeric_password_rejected(self):
        data = dict(SIGNUP, password="12345678")
        r = APIClient().post("/api/auth/signup/", data, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("password", r.json())


class DocumentWriteValidationTests(TestCase):
    def setUp(self):
        self.user, self.company = make_company("d@example.com", "CIN3")
        self.dtype = DocumentType.objects.create(
            company=self.company, code="CERT", name="Certificate"
        )
        self.template = DocumentTemplate.objects.create(
            company=self.company,
            document_type=self.dtype,
            template_name="t",
            template_json={},
            template_html="<p>{{name}}</p>",
        )
        self.client = APIClient()
        self.client.force_login(self.user)

    def payload(self, **extra):
        data = {
            "document_type": self.dtype.id,
            "template": self.template.id,
            "recipient": "Alice",
            "expiry_date": (datetime.date.today() + datetime.timedelta(days=30)).isoformat(),
            "document_json": {"name": "Alice"},
        }
        data.update(extra)
        return data

    def test_create_valid_is_pending(self):
        r = self.client.post("/api/documents/", self.payload(), format="json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.json()["status"], "PENDING")

    def test_cannot_create_directly_active(self):
        r = self.client.post("/api/documents/", self.payload(status="ACTIVE"), format="json")
        self.assertEqual(r.status_code, 400)

    def test_past_expiry_rejected(self):
        past = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
        r = self.client.post("/api/documents/", self.payload(expiry_date=past), format="json")
        self.assertEqual(r.status_code, 400)

    def test_never_expires_with_expiry_rejected(self):
        r = self.client.post("/api/documents/", self.payload(never_expires=True), format="json")
        self.assertEqual(r.status_code, 400)

    def test_missing_expiry_rejected(self):
        data = self.payload()
        data.pop("expiry_date")
        r = self.client.post("/api/documents/", data, format="json")
        self.assertEqual(r.status_code, 400)