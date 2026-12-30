import importlib
import json
import re
import tempfile
from datetime import date
from pathlib import Path

from django.apps import apps
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import CompanyProfile, User
from documents.models import (
    CompanyDocument,
    DocumentField,
    DocumentSequence,
    DocumentTemplate,
    DocumentType,
)
from documents.utils import render_certificate_html


class DocumentApiMixin:
    def setUp(self):
        self.user = User.objects.create_user(
            email="owner@example.com", password="pass12345"
        )
        self.company = CompanyProfile.objects.create(
            user=self.user,
            organisation_name="Acme",
            classification="private",
            country="IN",
            cin_number="CIN-1",
            status="ACTIVE",
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

        self.document_type = DocumentType.objects.create(
            company=self.company, code="CERT", name="Certificate"
        )
        self.template = DocumentTemplate.objects.create(
            company=self.company,
            document_type=self.document_type,
            template_name="cert",
            template_json={},
            template_html="<html></html>",
        )

    def _document(self, recipient, status):
        return CompanyDocument.objects.create(
            company=self.company,
            document_type=self.document_type,
            template=self.template,
            recipient=recipient,
            never_expires=True,
            status=status,
        )


class DocumentTypeDeleteTests(DocumentApiMixin, TestCase):
    def test_delete_preserves_active_and_deletes_inactive_documents(self):
        active = self._document("active", "ACTIVE")
        pending = self._document("pending", "PENDING")
        expired = self._document("expired", "EXPIRED")
        revoked = self._document("revoked", "REVOKED")
        pending_field = DocumentField.objects.create(
            document=pending, key="k", value="v"
        )

        response = self.client.delete(
            f"/api/document-types/{self.document_type.pk}/"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["documents_preserved"], 1)
        self.assertEqual(response.data["documents_deleted"], 3)
        self.assertEqual(response.data["templates_detached"], 1)

        active.refresh_from_db()
        self.assertIsNone(active.document_type)
        self.assertEqual(active.status, "ACTIVE")
        self.assertEqual(active.template_id, self.template.pk)

        self.assertFalse(
            CompanyDocument.objects.filter(
                pk__in=[pending.pk, expired.pk, revoked.pk]
            ).exists()
        )
        self.assertFalse(DocumentField.objects.filter(pk=pending_field.pk).exists())

        self.template.refresh_from_db()
        self.assertIsNone(self.template.document_type)
        self.assertFalse(
            DocumentType.objects.filter(pk=self.document_type.pk).exists()
        )

    def test_delete_without_documents_or_templates(self):
        self.template.delete()

        response = self.client.delete(
            f"/api/document-types/{self.document_type.pk}/"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["documents_preserved"], 0)
        self.assertEqual(response.data["documents_deleted"], 0)
        self.assertEqual(response.data["templates_detached"], 0)
        self.assertFalse(
            DocumentType.objects.filter(pk=self.document_type.pk).exists()
        )

    def test_cannot_delete_another_companys_document_type(self):
        other_user = User.objects.create_user(
            email="other@example.com", password="pass12345"
        )
        other_company = CompanyProfile.objects.create(
            user=other_user,
            organisation_name="Other",
            classification="private",
            country="IN",
            cin_number="CIN-2",
        )
        other_type = DocumentType.objects.create(
            company=other_company, code="X", name="Other type"
        )

        response = self.client.delete(f"/api/document-types/{other_type.pk}/")

        self.assertEqual(response.status_code, 404)
        self.assertTrue(DocumentType.objects.filter(pk=other_type.pk).exists())

    def test_document_list_serializes_preserved_document_with_null_type(self):
        self._document("active", "ACTIVE")

        self.client.delete(f"/api/document-types/{self.document_type.pk}/")
        response = self.client.get("/api/documents/list/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(len(response.data["results"]), 1)
        self.assertIsNone(response.data["results"][0]["document_type"])

    def test_verify_qr_with_null_document_type(self):
        active = self._document("active", "ACTIVE")

        self.client.delete(f"/api/document-types/{self.document_type.pk}/")
        response = self.client.get(f"/api/verify-qr/{active.uuid}/")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["verified"])
        self.assertIsNone(response.data["document_type"])


class ActiveDocumentLockTests(DocumentApiMixin, TestCase):
    def _update_payload(self, recipient="updated"):
        return {
            "document_type": self.document_type.pk,
            "template": self.template.pk,
            "recipient": recipient,
            "never_expires": True,
        }

    def test_put_active_document_is_blocked(self):
        active = self._document("active", "ACTIVE")

        response = self.client.put(
            f"/api/documents/{active.pk}/", self._update_payload()
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["detail"].code, "document_locked")
        active.refresh_from_db()
        self.assertEqual(active.recipient, "active")

    def test_delete_active_document_is_blocked(self):
        active = self._document("active", "ACTIVE")

        response = self.client.delete(f"/api/documents/{active.pk}/")

        self.assertEqual(response.status_code, 409)
        self.assertTrue(CompanyDocument.objects.filter(pk=active.pk).exists())

    def test_field_patch_on_active_document_is_blocked(self):
        active = self._document("active", "ACTIVE")
        field = DocumentField.objects.create(
            document=active, key="existing", value="old"
        )

        response = self.client.patch(
            f"/api/documents/{active.pk}/update-fields/",
            {"to_update": {"existing": "new"}, "to_add": {"extra": "x"}},
            format="json",
        )

        self.assertEqual(response.status_code, 409)
        field.refresh_from_db()
        self.assertEqual(field.value, "old")
        self.assertFalse(active.fields.filter(key="extra").exists())

    def test_status_change_on_active_document_is_allowed(self):
        active = self._document("active", "ACTIVE")

        response = self.client.patch(
            f"/api/documents/{active.pk}/status/", {"status": "REVOKED"}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], "REVOKED")
        active.refresh_from_db()
        self.assertEqual(active.status, "REVOKED")

    def test_put_pending_document_is_allowed(self):
        pending = self._document("pending", "PENDING")

        response = self.client.put(
            f"/api/documents/{pending.pk}/", self._update_payload("edited")
        )

        self.assertEqual(response.status_code, 200)
        pending.refresh_from_db()
        self.assertEqual(pending.recipient, "edited")

    def test_put_can_activate_pending_document_and_rewrite_fields(self):
        pending = self._document("pending", "PENDING")
        DocumentField.objects.create(document=pending, key="k", value="old")

        payload = self._update_payload("activated")
        payload["status"] = "ACTIVE"
        payload["document_json"] = {"k": "new"}

        response = self.client.put(
            f"/api/documents/{pending.pk}/", payload, format="json"
        )

        self.assertEqual(response.status_code, 200)
        pending.refresh_from_db()
        self.assertEqual(pending.status, "ACTIVE")
        self.assertEqual(pending.get_fields_dict(), {"k": "new"})

    def test_delete_template_used_by_active_document_is_blocked(self):
        active = self._document("active", "ACTIVE")

        response = self.client.delete(
            f"/api/document-template/{self.template.pk}"
        )

        self.assertEqual(response.status_code, 409)
        self.assertTrue(CompanyDocument.objects.filter(pk=active.pk).exists())


class DatabaseLockTests(DocumentApiMixin, TestCase):
    """Exercises the PostgreSQL triggers directly (skipped on other databases)."""

    def setUp(self):
        super().setUp()
        if connection.vendor != "postgresql":
            self.skipTest("The document lock trigger is PostgreSQL only")

    def test_orm_content_update_of_active_document_is_blocked(self):
        active = self._document("active", "ACTIVE")

        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                CompanyDocument.objects.filter(pk=active.pk).update(
                    recipient="hacked"
                )

        active.refresh_from_db()
        self.assertEqual(active.recipient, "active")

    def test_orm_status_update_of_active_document_is_allowed(self):
        active = self._document("active", "ACTIVE")

        CompanyDocument.objects.filter(pk=active.pk).update(status="REVOKED")

        active.refresh_from_db()
        self.assertEqual(active.status, "REVOKED")

    def test_orm_document_type_detach_of_active_document_is_allowed(self):
        active = self._document("active", "ACTIVE")

        CompanyDocument.objects.filter(pk=active.pk).update(document_type=None)

        active.refresh_from_db()
        self.assertIsNone(active.document_type)

    def test_orm_delete_of_active_document_is_blocked(self):
        active = self._document("active", "ACTIVE")
        active_pk = active.pk

        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                active.delete()

        self.assertTrue(CompanyDocument.objects.filter(pk=active_pk).exists())

    def test_orm_field_update_of_active_document_is_blocked(self):
        active = self._document("active", "ACTIVE")
        field = DocumentField.objects.create(
            document=active, key="k", value="old"
        )

        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                DocumentField.objects.filter(pk=field.pk).update(value="new")

        field.refresh_from_db()
        self.assertEqual(field.value, "old")

    def test_orm_update_of_pending_document_is_allowed(self):
        pending = self._document("pending", "PENDING")

        CompanyDocument.objects.filter(pk=pending.pk).update(recipient="edited")

        pending.refresh_from_db()
        self.assertEqual(pending.recipient, "edited")


class DocumentTypeTemplatePayloadTests(DocumentApiMixin, TestCase):
    def test_list_includes_templates_with_full_data(self):
        response = self.client.get("/api/document-types/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 1)

        templates = response.data["results"][0]["templates"]
        self.assertEqual(len(templates), 1)
        template = templates[0]
        self.assertEqual(template["id"], self.template.pk)
        self.assertEqual(template["template_name"], "cert")
        self.assertEqual(template["template_json"], {})
        self.assertEqual(template["template_html"], "<html></html>")
        self.assertNotIn("document_type", template)

    def test_detail_includes_templates_with_full_data(self):
        response = self.client.get(
            f"/api/document-types/{self.document_type.pk}/"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["templates"]), 1)
        self.assertEqual(
            response.data["templates"][0]["id"], self.template.pk
        )

    def test_document_type_without_templates_returns_empty_list(self):
        self.template.delete()

        response = self.client.get(
            f"/api/document-types/{self.document_type.pk}/"
        )

        self.assertEqual(response.data["templates"], [])

    def test_multiple_templates_are_all_returned(self):
        second = DocumentTemplate.objects.create(
            company=self.company,
            document_type=self.document_type,
            template_name="second",
            template_json={"a": 1},
            template_html="<p>2</p>",
        )

        response = self.client.get(
            f"/api/document-types/{self.document_type.pk}/"
        )

        ids = [template["id"] for template in response.data["templates"]]
        self.assertEqual(sorted(ids), sorted([self.template.pk, second.pk]))

    def test_other_companys_template_is_not_leaked(self):
        other_user = User.objects.create_user(
            email="other2@example.com", password="pass12345"
        )
        other_company = CompanyProfile.objects.create(
            user=other_user,
            organisation_name="Other",
            classification="private",
            country="IN",
            cin_number="CIN-3",
        )
        DocumentTemplate.objects.create(
            company=other_company,
            document_type=self.document_type,
            template_name="foreign",
            template_json={},
            template_html="",
        )

        response = self.client.get(
            f"/api/document-types/{self.document_type.pk}/"
        )

        names = [template["template_name"] for template in response.data["templates"]]
        self.assertEqual(names, ["cert"])


class TemplateUniquenessTests(DocumentApiMixin, TestCase):
    """Duplicate (company, template_name) must be a 400, never a DB 500."""

    def _payload(self, **overrides):
        payload = {
            "document_type": self.document_type.pk,
            "template_name": "cert",
            "template_json": {},
            "template_html": "<html></html>",
        }
        payload.update(overrides)
        return payload

    def test_duplicate_template_name_is_rejected(self):
        response = self.client.post(
            "/api/document-template/", self._payload(), format="json"
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("template_name", response.data)
        self.assertEqual(
            DocumentTemplate.objects.filter(
                company=self.company, template_name="cert"
            ).count(),
            1,
        )

    def test_renaming_template_onto_existing_name_is_rejected(self):
        other = DocumentTemplate.objects.create(
            company=self.company,
            template_name="other",
            template_json={},
            template_html="",
        )

        response = self.client.patch(
            f"/api/document-template/{other.pk}",
            {"template_name": "cert"},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        other.refresh_from_db()
        self.assertEqual(other.template_name, "other")

    def test_template_can_keep_its_own_name_on_update(self):
        response = self.client.patch(
            f"/api/document-template/{self.template.pk}",
            {"template_name": "cert", "template_html": "<html>v2</html>"},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.template.refresh_from_db()
        self.assertEqual(self.template.template_html, "<html>v2</html>")

    def test_same_name_is_allowed_for_another_company(self):
        other_user = User.objects.create_user(
            email="other3@example.com", password="pass12345"
        )
        CompanyProfile.objects.create(
            user=other_user,
            organisation_name="Other",
            classification="private",
            country="IN",
            cin_number="CIN-4",
            status="ACTIVE",
        )
        self.client.force_authenticate(user=other_user)

        payload = self._payload()
        payload.pop("document_type")  # belongs to the first company
        response = self.client.post(
            "/api/document-template/", payload, format="json"
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["template_name"], "cert")


class DocumentTypeUniquenessTests(DocumentApiMixin, TestCase):
    """Duplicate (company, code) must be a 400, never a DB 500."""

    def test_duplicate_code_is_rejected(self):
        response = self.client.post(
            "/api/document-types/",
            {"code": "CERT", "name": "Another certificate"},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("code", response.data)
        self.assertEqual(
            DocumentType.objects.filter(company=self.company, code="CERT").count(),
            1,
        )


class ExceptionHandlerTests(SimpleTestCase):
    def test_duplicate_key_becomes_readable_conflict(self):
        from backend.exception_handler import api_exception_handler

        exc = IntegrityError(
            'duplicate key value violates unique constraint '
            '"documents_documenttempla_company_id_template_name_8547b920_uniq"\n'
            "DETAIL:  Key (company_id, template_name)=(1, sample) already exists."
        )

        response = api_exception_handler(exc, {"view": None})

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["code"], "duplicate_entry")
        self.assertIn("template_name", response.data["errors"])
        self.assertIn("already exists", response.data["detail"])

    def test_unknown_integrity_error_still_returns_clean_json(self):
        from backend.exception_handler import api_exception_handler

        response = api_exception_handler(IntegrityError("boom"), {"view": None})

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["code"], "integrity_error")


CERTIFICATE_HTML = """<!DOCTYPE html>
<html>
<head>
    <meta name="template-editor" content="certificate-editor">
    <meta name="template-page-size" content="Certificate (Standard)">
    <meta name="template-dimensions-mm" content="297mm x 210mm">
    <meta name="template-orientation" content="landscape">
</head>
<body>
    <div class="canvas-stage"><h1>{{Recipient Name}}</h1></div>
    <script id="template-dynamic-values" type="application/json">
    {
        "templateId": "t-cert",
        "documentTypeId": "dt-cert",
        "documentTypeName": "Professional Certificate",
        "editor": "certificate-editor",
        "editorLabel": "Certificate Editor",
        "pageSpec": {
            "sizeName": "Certificate (Standard)",
            "widthMm": 297,
            "heightMm": 210,
            "orientation": "Landscape",
            "totalPages": 1
        },
        "placeholders": ["{{Recipient Name}}", "{{Course Title}}"],
        "dynamicVariables": [
            {"placeholder": "{{Recipient Name}}", "fieldName": "Recipient Name", "type": "text", "required": true, "sampleValue": "Jane Doe"},
            {"placeholder": "{{Course Title}}", "fieldName": "Course Title", "type": "text", "required": false, "sampleValue": "Intro"}
        ]
    }
    </script>
</body>
</html>
"""

DOCUMENT_HTML = """<!DOCTYPE html>
<html>
<head>
    <meta name="template-editor" content="document-editor">
    <meta name="template-page-size" content="A4">
    <meta name="template-dimensions-mm" content="210mm x 297mm">
    <meta name="template-orientation" content="portrait">
</head>
<body>
    <section class="doc-page" id="page-1"><p>{{Candidate Name}}</p></section>
    <!-- PAGE_BREAK -->
    <section class="doc-page" id="page-2"><p>{{Salary}}</p></section>
    <script id="template-dynamic-values" type="application/json">
    {
        "templateId": "t-offer",
        "documentTypeId": "dt-offer",
        "documentTypeName": "Offer Letter (India)",
        "editor": "document-editor",
        "editorLabel": "Document Editor",
        "pageSpec": {
            "sizeName": "A4",
            "widthMm": 210,
            "heightMm": 297,
            "orientation": "Portrait",
            "totalPages": 2
        },
        "placeholders": ["{{Candidate Name}}", "{{Salary}}"],
        "dynamicVariables": [
            {"placeholder": "{{Candidate Name}}", "fieldName": "Candidate Name", "type": "text", "required": true, "sampleValue": "Jane Doe"},
            {"placeholder": "{{Salary}}", "fieldName": "Salary", "type": "text", "required": true, "sampleValue": "100000"}
        ]
    }
    </script>
</body>
</html>
"""


class PredefinedTemplateApiTests(DocumentApiMixin, TestCase):
    """The predefined bundle is read from disk and served over the API."""

    def setUp(self):
        super().setUp()

        self.bundle = tempfile.TemporaryDirectory()
        self.addCleanup(self.bundle.cleanup)
        root = Path(self.bundle.name)
        (root / "certificate-editor").mkdir()
        (root / "document-editor").mkdir()

        self.cert_slug = "certificate-editor__professional-certificate"
        (root / "certificate-editor" / f"{self.cert_slug}.html").write_text(
            CERTIFICATE_HTML, encoding="utf-8"
        )
        (root / "certificate-editor" / f"{self.cert_slug}.json").write_text(
            json.dumps(
                {
                    "documentType": {
                        "id": "dt-cert",
                        "name": "Professional Certificate",
                        "validityDays": 365,
                    }
                }
            ),
            encoding="utf-8",
        )

        self.doc_slug = "document-editor__offer-letter-india"
        (root / "document-editor" / f"{self.doc_slug}.html").write_text(
            DOCUMENT_HTML, encoding="utf-8"
        )
        (root / "document-editor" / f"{self.doc_slug}.json").write_text(
            json.dumps(
                {
                    "name": "Offer Letter (India)",
                    "document_type": {"code": "OFFER", "name": "Offer Letter"},
                }
            ),
            encoding="utf-8",
        )

        self.override = override_settings(PREDEFINED_TEMPLATES_DIR=root)
        self.override.enable()
        self.addCleanup(self.override.disable)

    def test_list_returns_metadata_without_full_html(self):
        response = self.client.get("/api/predefined-templates/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [item["slug"] for item in response.data],
            [self.cert_slug, self.doc_slug],
        )

        certificate = response.data[0]
        self.assertEqual(certificate["id"], "dt-cert")
        self.assertEqual(certificate["name"], "Professional Certificate")
        self.assertEqual(certificate["editor"], "certificate-editor")
        self.assertEqual(certificate["editor_label"], "Certificate Editor")
        self.assertEqual(certificate["page_size"], "Certificate (Standard)")
        self.assertEqual(
            certificate["dimensions_mm"], {"width": 297, "height": 210}
        )
        self.assertEqual(certificate["orientation"], "landscape")
        self.assertEqual(certificate["pages"], 1)
        self.assertEqual(certificate["validity_days"], 365)
        self.assertEqual(
            [
                (field["name"], field["type"], field["required"])
                for field in certificate["dynamic_fields"]
            ],
            [("Recipient Name", "text", True), ("Course Title", "text", False)],
        )
        self.assertEqual(
            certificate["dynamic_fields"][0]["placeholder"], "{{Recipient Name}}"
        )
        self.assertEqual(
            certificate["document_type"], {"code": "CERT", "name": "Certificate"}
        )
        self.assertNotIn("template_html", certificate)

    def test_list_reads_multipage_document_metadata(self):
        response = self.client.get("/api/predefined-templates/")

        document = response.data[1]
        self.assertEqual(document["id"], "dt-offer")
        self.assertEqual(document["name"], "Offer Letter (India)")
        self.assertEqual(document["pages"], 2)
        self.assertEqual(document["orientation"], "portrait")
        self.assertEqual(
            [field["name"] for field in document["dynamic_fields"]],
            ["Candidate Name", "Salary"],
        )
        self.assertEqual(
            document["document_type"], {"code": "OFFER", "name": "Offer Letter"}
        )

    def test_detail_returns_html_and_json(self):
        response = self.client.get(
            f"/api/predefined-templates/{self.doc_slug}/"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["slug"], self.doc_slug)
        self.assertEqual(response.data["template_html"], DOCUMENT_HTML)
        self.assertEqual(response.data["template_json"]["name"], "Offer Letter (India)")
        self.assertEqual(response.data["pages"], 2)

    def test_unknown_slug_returns_404(self):
        response = self.client.get("/api/predefined-templates/does-not-exist/")

        self.assertEqual(response.status_code, 404)

    def test_import_creates_template_and_document_type(self):
        response = self.client.post(
            f"/api/predefined-templates/{self.doc_slug}/import/"
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["template_name"], "Offer Letter (India)")

        template = DocumentTemplate.objects.get(
            company=self.company, template_name="Offer Letter (India)"
        )
        self.assertEqual(template.template_html, DOCUMENT_HTML)
        self.assertEqual(template.template_json["name"], "Offer Letter (India)")

        document_type = template.document_type
        self.assertEqual(document_type.code, "OFFER")
        self.assertEqual(document_type.name, "Offer Letter")
        self.assertEqual(document_type.company, self.company)

    def test_import_infers_certificate_document_type(self):
        response = self.client.post(
            f"/api/predefined-templates/{self.cert_slug}/import/"
        )

        self.assertEqual(response.status_code, 201)
        template = DocumentTemplate.objects.get(
            company=self.company, template_name="Professional Certificate"
        )
        self.assertEqual(template.document_type.code, "CERT")

    def test_import_twice_returns_conflict_without_overwriting(self):
        first = self.client.post(
            f"/api/predefined-templates/{self.cert_slug}/import/"
        )
        self.assertEqual(first.status_code, 201)
        template_id = first.data["id"]

        second = self.client.post(
            f"/api/predefined-templates/{self.cert_slug}/import/"
        )

        self.assertEqual(second.status_code, 409)
        self.assertEqual(second.data["code"], "already_imported")
        self.assertEqual(second.data["template_id"], template_id)
        self.assertEqual(
            DocumentTemplate.objects.filter(
                company=self.company, template_name="Professional Certificate"
            ).count(),
            1,
        )

    def test_empty_bundle_directory_returns_empty_list(self):
        empty = tempfile.TemporaryDirectory()
        self.addCleanup(empty.cleanup)
        with override_settings(PREDEFINED_TEMPLATES_DIR=Path(empty.name)):
            response = self.client.get("/api/predefined-templates/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])


class CsrfEnforcementTests(TestCase):
    """Session-authenticated writes must carry a valid CSRF token."""

    def setUp(self):
        self.user = User.objects.create_user(
            email="csrf@example.com", password="pass12345"
        )
        CompanyProfile.objects.create(
            user=self.user,
            organisation_name="CSRF Co",
            classification="private",
            country="IN",
            cin_number="CIN-CSRF-1",
            status="ACTIVE",
        )
        # enforce_csrf_checks mirrors production behaviour.
        self.client = APIClient(enforce_csrf_checks=True)
        self.client.force_login(self.user)

    def test_write_without_csrf_token_is_rejected(self):
        response = self.client.post(
            "/api/document-types/",
            {"code": "CSRF1", "name": "CSRF Test"},
            format="json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(
            DocumentType.objects.filter(code="CSRF1").exists()
        )

    def test_write_with_csrf_token_succeeds(self):
        # Bootstrap the cookie, then echo it back in the header like the SPA.
        csrf_response = self.client.get("/api/auth/csrf/")
        self.assertEqual(csrf_response.status_code, 200)
        token = self.client.cookies["csrftoken"].value

        response = self.client.post(
            "/api/document-types/",
            {"code": "CSRF2", "name": "CSRF Test 2"},
            format="json",
            HTTP_X_CSRFTOKEN=token,
        )
        self.assertEqual(response.status_code, 201)
        self.assertTrue(DocumentType.objects.filter(code="CSRF2").exists())

    def test_public_verify_endpoint_needs_no_auth_or_csrf(self):
        self.client.logout()
        response = self.client.get(
            "/api/verify-qr/00000000-0000-0000-0000-000000000000/"
        )
        # Reaches the view (404 = unknown UUID) instead of 401/403.
        self.assertEqual(response.status_code, 404)

    def test_logout_requires_csrf_when_session_present(self):
        response = self.client.post("/api/auth/logout/")
        self.assertEqual(response.status_code, 403)


class CertificateHtmlRenderingTests(SimpleTestCase):
    """Field values are user input and must be escaped before injection."""

    def test_field_values_are_html_escaped(self):
        rendered = render_certificate_html(
            "<p>{{Recipient}}</p>",
            {"Recipient": "<script>alert(1)</script>"},
        )
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", rendered)
        self.assertNotIn("<script>", rendered)

    def test_quotes_are_escaped_to_prevent_attribute_breakout(self):
        rendered = render_certificate_html(
            '<p title="{{Name}}">{{Name}}</p>',
            {"Name": 'Bob "The Builder"'},
        )
        self.assertIn('title="Bob &quot;The Builder&quot;"', rendered)
        self.assertNotIn('title="Bob "', rendered)

    def test_backslashes_are_literal_not_regex_backreferences(self):
        rendered = render_certificate_html(
            "<p>{{Path}}</p>",
            {"Path": r"C:\temp\1\g<0>"},
        )
        self.assertIn(r"C:\temp\1\g&lt;0&gt;", rendered)

    def test_normal_substitution_is_case_insensitive(self):
        rendered = render_certificate_html(
            "<h1>{{recipient name}}</h1>",
            {"recipient name": "Ada"},
        )
        self.assertEqual(rendered, "<h1>Ada</h1>")

    def test_dummy_qr_is_left_untouched_without_verify_url(self):
        template = (
            '<img src="https://api.qrserver.com/v1/create-qr-code/'
            '?size=150x150&data=dummy">'
        )
        self.assertEqual(render_certificate_html(template, {}, None), template)

    def test_real_qr_is_injected_when_verify_url_supplied(self):
        template = (
            '<img src="https://api.qrserver.com/v1/create-qr-code/'
            '?size=150x150&data=dummy">'
        )
        rendered = render_certificate_html(
            template, {}, "https://example.com/verify/abc"
        )
        self.assertIn("data:image/png;base64,", rendered)
        self.assertNotIn("qrserver.com", rendered)


class PaginationShapeTests(DocumentApiMixin, TestCase):
    """List endpoints expose bounded, metadata-carrying responses."""

    def test_document_list_is_paginated(self):
        self._document("one", "PENDING")

        response = self.client.get("/api/documents/list/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(len(response.data["results"]), 1)
        self.assertIsNone(response.data["next"])
        self.assertIsNone(response.data["previous"])

    def test_document_type_list_is_paginated(self):
        response = self.client.get("/api/document-types/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(len(response.data["results"]), 1)
        self.assertIn("results", response.data)

    def test_templates_by_type_keeps_templates_key_plus_metadata(self):
        response = self.client.get(
            f"/api/document-types/{self.document_type.pk}/templates/"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(len(response.data["templates"]), 1)

    def test_documents_by_type_keeps_documents_key_plus_metadata(self):
        self._document("one", "PENDING")

        response = self.client.get(
            f"/api/document-types/{self.document_type.pk}/documents/"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(len(response.data["documents"]), 1)


class DocumentReferenceTests(DocumentApiMixin, TestCase):
    """Company-scoped human-readable references stay stable and unique."""

    def test_reference_format(self):
        document = self._document("one", "PENDING")

        self.assertRegex(
            document.reference,
            rf"^ACME-CERT-{document.created_at.year}-\d{{6}}$",
        )
        self.assertTrue(document.reference.endswith("000001"))

    def test_sequence_increments_per_company_type_and_year(self):
        first = self._document("one", "PENDING")
        second = self._document("two", "PENDING")

        self.assertEqual(int(first.reference[-6:]) + 1, int(second.reference[-6:]))

        other_type = DocumentType.objects.create(
            company=self.company, code="OTHER", name="Other"
        )
        other = CompanyDocument.objects.create(
            company=self.company,
            document_type=other_type,
            recipient="three",
            never_expires=True,
        )
        self.assertIn("-OTHER-", other.reference)
        self.assertTrue(other.reference.endswith("000001"))

        older = CompanyDocument.objects.create(
            company=self.company,
            document_type=self.document_type,
            recipient="four",
            issued_date=date(2025, 5, 1),
            never_expires=True,
        )
        self.assertIn("-2025-000001", older.reference)

    def test_null_document_type_uses_generic_code(self):
        document = CompanyDocument.objects.create(
            company=self.company,
            document_type=None,
            recipient="none",
            never_expires=True,
        )

        self.assertIn("-GEN-", document.reference)

    def test_reference_does_not_change_when_type_code_changes(self):
        document = self._document("one", "PENDING")
        original = document.reference

        self.document_type.code = "RENAMED"
        self.document_type.save(update_fields=["code"])
        second = self._document("two", "PENDING")
        document.refresh_from_db()

        self.assertEqual(document.reference, original)
        self.assertIn("-RENAMED-", second.reference)

    def test_short_code_collisions_get_a_suffix(self):
        second_user = User.objects.create_user(
            email="second@example.com", password="pass12345"
        )
        second = CompanyProfile.objects.create(
            user=second_user,
            organisation_name="Acme Ltd",
            classification="private",
            country="IN",
            cin_number="CIN-2",
        )
        third_user = User.objects.create_user(
            email="third@example.com", password="pass12345"
        )
        third = CompanyProfile.objects.create(
            user=third_user,
            organisation_name="Acme Inc",
            classification="private",
            country="IN",
            cin_number="CIN-3",
        )

        self.assertEqual(self.company.short_code, "ACME")
        self.assertEqual(second.short_code, "ACME2")
        self.assertEqual(third.short_code, "ACME3")

    def test_client_cannot_choose_a_reference(self):
        response = self.client.post(
            "/api/documents/",
            {
                "document_type": self.document_type.pk,
                "template": self.template.pk,
                "recipient": "spoof",
                "never_expires": True,
                "document_json": {},
                "reference": "HACK-XXXX-0000-999999",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        self.assertNotEqual(response.data["reference"], "HACK-XXXX-0000-999999")
        self.assertIn("-CERT-", response.data["reference"])

    def test_lookup_by_reference(self):
        document = self._document("one", "PENDING")

        response = self.client.get(
            f"/api/documents/by-reference/{document.reference}/"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["id"], document.pk)
        self.assertEqual(response.data["reference"], document.reference)

    def test_lookup_is_case_insensitive(self):
        document = self._document("one", "PENDING")

        response = self.client.get(
            f"/api/documents/by-reference/{document.reference.lower()}/"
        )

        self.assertEqual(response.status_code, 200)

    def test_lookup_is_scoped_to_the_callers_company(self):
        document = self._document("one", "PENDING")
        other_user = User.objects.create_user(
            email="other@example.com", password="pass12345"
        )
        CompanyProfile.objects.create(
            user=other_user,
            organisation_name="Other Co",
            classification="private",
            country="IN",
            cin_number="CIN-OTHER",
            status="ACTIVE",
        )
        self.client.force_authenticate(user=other_user)

        response = self.client.get(
            f"/api/documents/by-reference/{document.reference}/"
        )

        self.assertEqual(response.status_code, 404)

    def test_backfill_assigns_references_to_legacy_documents(self):
        first = self._document("one", "PENDING")
        second = self._document("two", "PENDING")
        for legacy in (first, second):
            legacy.reference = f"LEGACY-{legacy.pk}"
            legacy.save(update_fields=["reference"])
        DocumentSequence.objects.all().delete()

        migration = importlib.import_module(
            "documents.migrations.0014_backfill_document_references"
        )
        migration.backfill_references(apps, None)
        first.refresh_from_db()
        second.refresh_from_db()

        self.assertNotEqual(first.reference, "")
        self.assertNotEqual(second.reference, "")
        self.assertEqual(int(first.reference[-6:]) + 1, int(second.reference[-6:]))
        sequence = DocumentSequence.objects.get(
            company=self.company, type_code="CERT", year=first.created_at.year
        )
        self.assertEqual(sequence.last_value, 2)


class CompanyCodeAdminTests(DocumentApiMixin, TestCase):
    def test_short_code_is_locked_once_documents_exist(self):
        from django.contrib import admin
        from django.test import RequestFactory

        from accounts.admin import CompanyProfileAdmin

        model_admin = CompanyProfileAdmin(CompanyProfile, admin.site)
        request = RequestFactory().get("/admin/")

        self.assertNotIn("short_code", model_admin.get_readonly_fields(request, None))
        self._document("one", "PENDING")
        self.assertIn(
            "short_code", model_admin.get_readonly_fields(request, self.company)
        )


class CertificateReferencePlaceholderTests(DocumentApiMixin, TestCase):
    def test_reference_is_available_as_a_template_placeholder(self):
        document = self._document("one", "PENDING")
        template = DocumentTemplate.objects.create(
            company=self.company,
            document_type=self.document_type,
            template_name="with-reference",
            template_json={},
            template_html="<html><body>{{reference}}</body></html>",
        )

        response = self.client.post(
            "/api/render/",
            {"template_id": template.pk, "document_id": document.pk},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(document.reference, response.data["rendered_html"])

    @override_settings(CERT_FRONTEND_URL=None)
    def test_active_document_render_requires_frontend_url(self):
        document = self._document("active", "ACTIVE")
        response = self.client.post(
            "/api/render/",
            {"template_id": self.template.pk, "document_id": document.pk},
            format="json",
        )

        self.assertEqual(response.status_code, 503)
        self.assertIn("CERT_FRONTEND_URL", response.data["detail"])

class IssuedDesignTests(DocumentApiMixin, TestCase):
    """An issued document keeps the design it was issued with."""

    OLD = "<html><body>OLD {{NAME}}</body></html>"
    NEW = "<html><body>NEW {{NAME}}</body></html>"

    def setUp(self):
        super().setUp()
        DocumentTemplate.objects.filter(pk=self.template.pk).update(template_html=self.OLD)

    # Creates a certificate that is not issued yet.
    def _draft(self, name):
        document = self._document(name, "PENDING")
        DocumentField.objects.create(document=document, key="NAME", value=name)
        return document

    def _set_status(self, document, status):
        response = self.client.patch(
            f"/api/documents/{document.pk}/status/", {"status": status}, format="json"
        )
        self.assertEqual(response.status_code, 200)

    # Changes the template design the way the app does.
    def _edit_template(self, html):
        response = self.client.put(
            f"/api/document-template/{self.template.pk}",
            {
                "document_type": self.document_type.pk,
                "template_name": "cert",
                "template_json": {},
                "template_html": html,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)

    @override_settings(CERT_FRONTEND_URL="https://app.example.com")
    def _render(self, document, template=None):
        response = self.client.post(
            "/api/render/",
            {"template_id": (template or self.template).pk, "document_id": document.pk},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        return response.data["rendered_html"]

    def test_editing_the_template_does_not_change_issued_documents(self):
        first = self._draft("Ann")
        self._set_status(first, "ACTIVE")
        self._edit_template(self.NEW)
        second = self._draft("Bob")
        self._set_status(second, "ACTIVE")

        self.assertIn("OLD Ann", self._render(first))
        self.assertIn("NEW Bob", self._render(second))

    def test_drafts_follow_the_template(self):
        draft = self._draft("Ann")
        self.assertIn("OLD Ann", self._render(draft))
        self._edit_template(self.NEW)
        self.assertIn("NEW Ann", self._render(draft))
        draft.refresh_from_db()
        self.assertIsNone(draft.issued_design_id)

    def test_design_survives_revoking_and_reactivating(self):
        document = self._draft("Ann")
        self._set_status(document, "ACTIVE")
        self._edit_template(self.NEW)
        self._set_status(document, "REVOKED")
        self.assertIn("OLD Ann", self._render(document))
        self._set_status(document, "ACTIVE")
        self.assertIn("OLD Ann", self._render(document))

    # Sends a full edit of a certificate, as the app does.
    def _put(self, document, **changes):
        payload = {
            "document_type": self.document_type.pk,
            "template": self.template.pk,
            "recipient": document.recipient,
            "never_expires": True,
            # The app sends its row keys along with the values.
            "document_json": {"id": "7", "status": "x", "NAME": document.recipient},
        }
        payload.update(changes)
        return self.client.put(f"/api/documents/{document.pk}/", payload, format="json")

    def test_issued_document_cannot_go_back_to_pending(self):
        for status in ("ACTIVE", "REVOKED", "EXPIRED"):
            document = self._draft(status)
            self._set_status(document, "ACTIVE")
            if status != "ACTIVE":
                self._set_status(document, status)
            response = self.client.patch(
                f"/api/documents/{document.pk}/status/", {"status": "PENDING"}, format="json"
            )
            self.assertEqual(response.status_code, 409)
            self.assertEqual(self._put(document, status="PENDING").status_code, 409)
            document.refresh_from_db()
            self.assertEqual(document.status, status)

    def test_revoked_and_expired_content_is_locked(self):
        for status in ("REVOKED", "EXPIRED"):
            document = self._draft(status)
            self._set_status(document, "ACTIVE")
            self._set_status(document, status)
            fields = document.get_fields_dict()

            self.assertEqual(self._put(document, recipient="Other").status_code, 409)
            self.assertEqual(
                self._put(document, document_json={"NAME": "Other"}).status_code, 409
            )
            self.assertEqual(self._put(document, document_json={}).status_code, 409)
            response = self.client.patch(
                f"/api/documents/{document.pk}/update-fields/",
                {"to_update": {"NAME": "Other"}},
                format="json",
            )
            self.assertEqual(response.status_code, 409)
            document.refresh_from_db()
            self.assertEqual(document.recipient, status)
            self.assertEqual(document.get_fields_dict(), fields)

    def test_expired_document_can_still_be_renewed(self):
        document = self._draft("Ann")
        self._set_status(document, "ACTIVE")
        self._edit_template(self.NEW)
        self._set_status(document, "EXPIRED")

        response = self._put(document, never_expires=False, expiry_date="2999-01-01")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["expiry_date"], "2999-01-01")
        self._set_status(document, "ACTIVE")
        self.assertIn("OLD Ann", self._render(document))
        self.assertEqual(document.get_fields_dict(), {"NAME": "Ann"})

    def test_another_template_id_does_not_change_an_issued_document(self):
        document = self._draft("Ann")
        self._set_status(document, "ACTIVE")
        other = DocumentTemplate.objects.create(
            company=self.company,
            document_type=self.document_type,
            template_name="other",
            template_json={},
            template_html=self.NEW,
        )
        self.assertIn("OLD Ann", self._render(document, other))

    def test_issuing_through_put_keeps_the_design(self):
        document = self._draft("Ann")
        response = self.client.put(
            f"/api/documents/{document.pk}/",
            {
                "document_type": self.document_type.pk,
                "template": self.template.pk,
                "recipient": "Ann",
                "never_expires": True,
                "document_json": {"NAME": "Ann"},
                "status": "ACTIVE",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self._edit_template(self.NEW)
        self.assertIn("OLD Ann", self._render(document))

    def test_same_design_is_stored_once(self):
        for name in ("Ann", "Bob", "Cy"):
            self._set_status(self._draft(name), "ACTIVE")
        self.assertEqual(self.company.issued_designs.count(), 1)

    def test_responses_do_not_expose_the_design(self):
        document = self._draft("Ann")
        self._set_status(document, "ACTIVE")
        response = self.client.get(f"/api/documents/{document.pk}/")
        self.assertEqual(
            set(response.data),
            {
                "id", "reference", "uuid", "document_type", "recipient", "fields",
                "issued_date", "expiry_date", "never_expires", "status",
                # Code printed on the document.
                "verification_code",
            },
        )

    def test_issued_document_without_saved_design_uses_the_template(self):
        document = self._draft("Ann")
        CompanyDocument.objects.filter(pk=document.pk).update(status="ACTIVE")
        self.assertIn("OLD Ann", self._render(document))

    def test_backfill_freezes_documents_issued_earlier(self):
        issued = self._draft("Ann")
        draft = self._draft("Bob")
        CompanyDocument.objects.filter(pk=issued.pk).update(status="ACTIVE")
        migration = importlib.import_module(
            "documents.migrations.0016_backfill_issued_designs"
        )
        migration.backfill_issued_designs(apps, None)
        migration.backfill_issued_designs(apps, None)  # safe to repeat

        self._edit_template(self.NEW)
        self.assertIn("OLD Ann", self._render(issued))
        self.assertIn("NEW Bob", self._render(draft))
        self.assertEqual(self.company.issued_designs.count(), 1)


class VerificationCodeTests(DocumentApiMixin, TestCase):
    """The typed code of an issued document."""

    FORMAT = r"^[2-9A-HJ-NP-Z]{4}(-[2-9A-HJ-NP-Z]{4}){2}$"

    # Issues a draft the way the app does and returns the API answer.
    def _issue(self, document):
        response = self.client.patch(
            f"/api/documents/{document.pk}/status/", {"status": "ACTIVE"}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        return response.data

    # Checks a code as a visitor who isn't signed in.
    def _check(self, code):
        return APIClient().get(f"/api/verify-code/{code}/")

    def test_code_is_given_on_issue_and_not_before(self):
        draft = self._document("Ann", "PENDING")
        self.assertIsNone(draft.verification_code)
        code = self._issue(draft)["verification_code"]
        self.assertRegex(code, self.FORMAT)
        draft.refresh_from_db()
        self.assertEqual(draft.verification_code, code)

    def test_code_is_saved_when_only_the_status_is_saved(self):
        draft = self._document("Ann", "PENDING")
        draft.status = "ACTIVE"
        draft.save(update_fields=["status"])
        draft.refresh_from_db()
        self.assertRegex(draft.verification_code, self.FORMAT)

    def test_code_never_changes(self):
        document = self._document("Ann", "ACTIVE")
        code = document.verification_code
        for status in ("REVOKED", "ACTIVE", "EXPIRED", "ACTIVE"):
            document.status = status
            document.save()
            document.refresh_from_db()
            self.assertEqual(document.verification_code, code)

    def test_issuing_twice_at_once_keeps_the_first_code(self):
        first = self._document("Ann", "PENDING")
        second = CompanyDocument.objects.get(pk=first.pk)
        for copy in (first, second):
            copy.status = "ACTIVE"
            copy.save()
        self.assertEqual(first.verification_code, second.verification_code)

    def test_code_cannot_be_chosen_by_the_caller(self):
        document = self._document("Ann", "PENDING")
        response = self.client.patch(
            f"/api/documents/{document.pk}/status/",
            {"status": "ACTIVE", "verification_code": "AAAA-AAAA-AAAA"},
            format="json",
        )
        self.assertNotEqual(response.data["verification_code"], "AAAA-AAAA-AAAA")

    def test_typed_code_answers_like_the_qr(self):
        document = self._document("Ann", "ACTIVE")
        code = document.verification_code
        scanned = APIClient().get(f"/api/verify-qr/{document.uuid}/")
        self.assertTrue(scanned.data["verified"])
        self.assertEqual(scanned.data["verification_code"], code)
        # As printed, small letters, no dashes, spaces.
        for typed in (code, code.lower(), code.replace("-", ""), code.replace("-", " ")):
            response = self._check(typed)
            self.assertEqual(response.status_code, 200, typed)
            self.assertEqual(response.data, scanned.data)

    def test_revoked_and_expired_documents_are_not_verified(self):
        document = self._document("Ann", "ACTIVE")
        for status in ("REVOKED", "EXPIRED"):
            CompanyDocument.objects.filter(pk=document.pk).update(status=status)
            response = self._check(document.verification_code)
            self.assertEqual(response.status_code, 403)
            self.assertEqual(
                response.data, {"verified": False, "reason": f"Document status: {status}"}
            )

    def test_wrong_codes_and_other_numbers_are_not_found(self):
        document = self._document("Ann", "ACTIVE")
        self._document("Draft", "PENDING")
        for typed in ("2222-2222-2222", "None", "0OI1-0OI1-0OI1", document.reference, "-", "x" * 500):
            response = self._check(typed)
            self.assertEqual(response.status_code, 404, typed)
            self.assertFalse(response.data["verified"])

    @override_settings(CERT_FRONTEND_URL="https://app.example.com")
    def test_code_can_be_printed_by_a_design(self):
        DocumentTemplate.objects.filter(pk=self.template.pk).update(
            template_html="<html><body>{{verification_code}}</body></html>"
        )
        document = self._document("Ann", "PENDING")
        payload = {"template_id": self.template.pk, "document_id": document.pk}
        draft = self.client.post("/api/render/", payload, format="json").data
        self.assertIn("Code is added when issued", draft["rendered_html"])
        self.assertIsNone(draft["verification_code"])
        code = self._issue(document)["verification_code"]
        issued = self.client.post("/api/render/", payload, format="json").data
        self.assertIn(code, issued["rendered_html"])
        self.assertEqual(issued["verification_code"], code)
        # The issuer printed with the code comes from the server, not the browser.
        self.assertEqual(issued["company"], self.company.organisation_name)
        self.assertIsNone(issued["company_logo"])

    def test_documents_issued_before_get_a_code(self):
        issued = [self._document(f"P{n}", "ACTIVE") for n in range(3)]
        draft = self._document("Draft", "PENDING")
        CompanyDocument.objects.update(verification_code=None)
        migration = importlib.import_module(
            "documents.migrations.0018_backfill_verification_codes"
        )
        migration.backfill_codes(apps, None)
        codes = set()
        for document in issued:
            document.refresh_from_db()
            self.assertRegex(document.verification_code, self.FORMAT)
            codes.add(document.verification_code)
        self.assertEqual(len(codes), 3)
        draft.refresh_from_db()
        self.assertIsNone(draft.verification_code)
