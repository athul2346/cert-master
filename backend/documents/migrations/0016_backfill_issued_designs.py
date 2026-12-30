import hashlib

from django.db import migrations


def backfill_issued_designs(apps, schema_editor):
    """Give documents issued before this change their template's current design."""
    CompanyDocument = apps.get_model("documents", "CompanyDocument")
    DocumentTemplate = apps.get_model("documents", "DocumentTemplate")
    IssuedDesign = apps.get_model("documents", "IssuedDesign")

    issued = CompanyDocument.objects.exclude(status="PENDING").filter(
        issued_design__isnull=True, template__isnull=False
    )
    template_ids = list(issued.order_by().values_list("template_id", flat=True).distinct())
    # One at a time: designs can be large.
    for template_id in template_ids:
        template = DocumentTemplate.objects.only("company_id", "template_html").get(pk=template_id)
        design, _ = IssuedDesign.objects.get_or_create(
            company_id=template.company_id,
            checksum=hashlib.sha256(template.template_html.encode()).hexdigest(),
            defaults={"template_html": template.template_html},
        )
        # Only this column changes, which the ACTIVE lock trigger allows.
        issued.filter(template_id=template_id).update(issued_design=design)


class Migration(migrations.Migration):

    dependencies = [
        ("documents", "0015_issued_design"),
    ]

    operations = [
        # Undoing needs no step: reversing 0015 removes the designs.
        migrations.RunPython(backfill_issued_designs, migrations.RunPython.noop),
    ]
