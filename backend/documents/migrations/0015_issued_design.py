import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0006_backfill_company_short_codes"),
        ("documents", "0014_backfill_document_references"),
    ]

    operations = [
        # New table with the designs of issued certificates.
        migrations.CreateModel(
            name="IssuedDesign",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("template_html", models.TextField()),
                ("checksum", models.CharField(max_length=64)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "company",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="issued_designs",
                        to="accounts.companyprofile",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=("company", "checksum"), name="unique_issued_design")
                ],
            },
        ),
        # Link from a certificate to its design; empty for drafts.
        migrations.AddField(
            model_name="companydocument",
            name="issued_design",
            field=models.ForeignKey(
                blank=True,
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.RESTRICT,
                related_name="documents",
                to="documents.issueddesign",
            ),
        ),
    ]
