import hashlib
import re
import secrets

from django.db import models, transaction
from django.utils import timezone
from accounts.models import CompanyProfile
import uuid

GENERIC_TYPE_CODE = "GEN"


def reference_type_code(document_type):
    """Snapshot a document type code as a safe, compact reference segment."""
    code = document_type.code if document_type else ""
    code = re.sub(r"[^A-Za-z0-9]", "", code or "").upper()
    return code[:10] or GENERIC_TYPE_CODE


def reference_year(document):
    """Issuance year, falling back to creation year for undated documents."""
    if document.issued_date:
        return document.issued_date.year
    if document.created_at:
        return document.created_at.year
    return timezone.localdate().year


def allocate_reference(document):
    """Allocate the next reference in the document's company/type/year bucket.

    Call inside transaction.atomic(): the row lock must be held until the
    document insert commits so two concurrent creates cannot get the same
    sequence number.
    """
    sequence, _ = DocumentSequence.objects.get_or_create(
        company=document.company,
        type_code=reference_type_code(document.document_type),
        year=reference_year(document),
        defaults={"last_value": 0},
    )
    sequence = DocumentSequence.objects.select_for_update().get(pk=sequence.pk)
    sequence.last_value += 1
    sequence.save(update_fields=["last_value"])
    return (
        f"{document.company.short_code}-{sequence.type_code}-"
        f"{sequence.year}-{sequence.last_value:06d}"
    )


# Verification code printed on issued documents, typed by people who can't scan
# the QR. Letters and digits that look alike (0/O, 1/I) are left out.
VERIFICATION_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
VERIFICATION_LENGTH = 12


def new_verification_code():
    """Random code such as 7KQ4-M9XP-2H6T; not derived from the document."""
    code = "".join(
        secrets.choice(VERIFICATION_ALPHABET) for _ in range(VERIFICATION_LENGTH)
    )
    return "-".join(code[i:i + 4] for i in range(0, VERIFICATION_LENGTH, 4))


def clean_verification_code(typed):
    """Typed code in its stored form, or None if it can't be a code.

    Small letters, spaces and missing dashes are accepted.
    """
    code = re.sub(r"[\s-]", "", typed or "").upper()
    if len(code) != VERIFICATION_LENGTH or set(code) - set(VERIFICATION_ALPHABET):
        return None
    return "-".join(code[i:i + 4] for i in range(0, VERIFICATION_LENGTH, 4))


class DocumentSequence(models.Model):
    """Per-company, per-type, per-year counter for certificate references."""

    company = models.ForeignKey(
        CompanyProfile,
        on_delete=models.CASCADE,
        related_name="document_sequences",
    )
    # Stored as a string snapshot so renaming/deleting a DocumentType never
    # changes an already-issued reference or breaks its counter.
    type_code = models.CharField(max_length=10)
    year = models.PositiveIntegerField()
    last_value = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["company", "type_code", "year"],
                name="unique_document_sequence",
            )
        ]

    def __str__(self):
        return f"{self.company.short_code}-{self.type_code}-{self.year}: {self.last_value}"

class DocumentType(models.Model):
    company = models.ForeignKey(
        CompanyProfile,
        on_delete=models.CASCADE,
        related_name="document_types",
        null=True,
        blank=True
    )
    code = models.CharField(max_length=50)
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    document_canvas = models.CharField(max_length=255, blank=True)
    is_mandatory = models.BooleanField(default=False)

    class Meta:
        unique_together = ["company", "code"]

    def __str__(self):
        return self.name
    

class DocumentTemplate(models.Model):
    company = models.ForeignKey(
        CompanyProfile,
        on_delete=models.CASCADE,
        related_name="templates"
    )
    document_type = models.ForeignKey(
        DocumentType,
        on_delete=models.CASCADE,
        related_name="templates",
        null=True,
        blank=True
    )
    template_name = models.CharField(max_length=50)
    template_json = models.JSONField(null=False)
    template_html = models.TextField()

    class Meta:
        unique_together = ["company", "template_name"]

class IssuedDesign(models.Model):
    """The template HTML as it was when documents were issued with it.

    Templates stay editable, so an issued document points to this copy instead
    of the live template. The same design is stored once, however many
    documents are issued with it (designs can embed images and be large).
    """

    company = models.ForeignKey(
        CompanyProfile,
        on_delete=models.CASCADE,
        related_name="issued_designs",
    )
    template_html = models.TextField()
    # Fingerprint of the HTML, used to store the same design only once.
    checksum = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["company", "checksum"],
                name="unique_issued_design",
            )
        ]

    def __str__(self):
        return f"{self.company_id} - {self.checksum[:12]}"

    @classmethod
    def for_template(cls, template_id):
        """Copy of the template as stored now, or None if it doesn't exist."""
        # Read it fresh: a cached document.template may be out of date.
        template = (
            DocumentTemplate.objects.filter(pk=template_id)
            .only("company_id", "template_html")
            .first()
        )
        if template is None:
            return None
        design, _ = cls.objects.get_or_create(
            company_id=template.company_id,
            checksum=hashlib.sha256(template.template_html.encode()).hexdigest(),
            defaults={"template_html": template.template_html},
        )
        return design


# class QRRecord(models.Model):
#     id = models.UUIDField(
#         primary_key=True,
#         default=uuid.uuid4,
#         editable=False
#     )
#     payload = models.JSONField()
#     is_active = models.BooleanField(default=True)
#     created_at = models.DateTimeField(auto_now_add=True)
#     def __str__(self):
#         return str(self.id)



class CompanyDocument(models.Model):
    STATUS_CHOICES = (
        ("PENDING", "Pending"),
        ("ACTIVE", "Active"),
        ("EXPIRED", "Expired"),
        ("REVOKED", "Revoked"),
    )

    company = models.ForeignKey(
        CompanyProfile,
        on_delete=models.CASCADE,
        related_name="documents"
    )

    document_type = models.ForeignKey(
        DocumentType,
        on_delete=models.PROTECT,
        related_name="company_documents",
        null=True,
        blank=True,
    )

    template = models.ForeignKey(
        DocumentTemplate,
        on_delete=models.CASCADE,
        related_name="template_documents",
        null=True,
        blank=True,
    )

    # Design the document was issued with. Empty until it becomes ACTIVE.
    issued_design = models.ForeignKey(
        IssuedDesign,
        on_delete=models.RESTRICT,
        related_name="documents",
        null=True,
        blank=True,
        editable=False,
    )

    # qr = models.OneToOneField(
    #     QRRecord,
    #     on_delete=models.PROTECT,
    #     related_name="document",
    #     null=True,
    #     blank=True
    # )

    recipient = models.CharField(
        max_length=255,
        help_text="Document recipient / authority name",
        default=None
    )

    issued_date = models.DateField(null=True, blank=True)

    expiry_date = models.DateField(null=True, blank=True)

    never_expires = models.BooleanField(default=False)

    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default="PENDING"
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    # Human-readable, company-scoped certificate number. Never derived from
    # mutable fields and never regenerated once issued.
    reference = models.CharField(max_length=64, unique=True, editable=False)
    # Code for checking the document by typing. Given when the document is
    # issued and never changed afterwards; empty for drafts.
    verification_code = models.CharField(
        max_length=14, unique=True, null=True, blank=True, editable=False
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["company", "document_type", "recipient"],
                name="unique_company_document"
            )
        ]
        indexes = [
            models.Index(fields=["company", "document_type"]),
            models.Index(fields=["recipient"]),
            models.Index(fields=["status"]),
        ]

    def _sync_issued_design(self, update_fields):
        """Keep the design when the document is issued; returns True if changed.

        Revoking, expiring and reactivating keep the design. Only a document
        that goes back to PENDING is a draft again and is issued anew.
        """
        if update_fields is not None and "status" not in update_fields:
            return False
        # Issued now: keep a copy of the design.
        if self.status == "ACTIVE" and not self.issued_design_id and self.template_id:
            self.issued_design = IssuedDesign.for_template(self.template_id)
            return self.issued_design_id is not None
        # Draft again: follow the live template.
        if self.status == "PENDING" and self.issued_design_id:
            self.issued_design = None
            return True
        return False

    def _ensure_verification_code(self, update_fields):
        """Give an issued document its code once; returns True if it was set."""
        if update_fields is not None and "status" not in update_fields:
            return False
        if self.status != "ACTIVE" or self.verification_code:
            return False
        # Issued twice at the same moment: keep the code that was saved first.
        stored = (
            CompanyDocument.objects.select_for_update()
            .filter(pk=self.pk)
            .values_list("verification_code", flat=True)
            .first()
            if self.pk
            else None
        )
        code = stored or new_verification_code()
        while not stored and CompanyDocument.objects.filter(verification_code=code).exists():
            code = new_verification_code()
        self.verification_code = code
        return True

    @transaction.atomic
    def save(self, *args, **kwargs):
        # Also write the verification code when only some columns are saved.
        if self._ensure_verification_code(kwargs.get("update_fields")):
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = set(kwargs["update_fields"]) | {"verification_code"}
        # Also write the design when only some columns are being saved.
        if self._sync_issued_design(kwargs.get("update_fields")):
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = set(kwargs["update_fields"]) | {"issued_design"}
        if not self.reference:
            update_fields = kwargs.get("update_fields")
            with transaction.atomic():
                self.reference = allocate_reference(self)
                if update_fields is not None:
                    kwargs["update_fields"] = set(update_fields) | {"reference"}
                super().save(*args, **kwargs)
            return
        super().save(*args, **kwargs)

    def __str__(self):
        document_type_name = self.document_type.name if self.document_type else "No document type"
        return f"{self.company.organisation_name} - {document_type_name} - {self.recipient}"

    def get_fields_dict(self):
        return {field.key: field.value for field in self.fields.all()}


class DocumentField(models.Model):
    document = models.ForeignKey(
        CompanyDocument,
        on_delete=models.CASCADE,
        related_name="fields"
    )
    key = models.CharField(max_length=100)
    value = models.TextField()

    class Meta:
        unique_together = ["document", "key"]
        indexes = [
            models.Index(fields=["document", "key"]),
        ]

    def __str__(self):
        return f"{self.document.id} - {self.key}: {self.value[:20]}"
