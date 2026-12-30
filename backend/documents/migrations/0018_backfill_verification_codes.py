import secrets

from django.db import migrations

# Copied from documents.models so this migration never changes with it.
ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"


def new_code():
    code = "".join(secrets.choice(ALPHABET) for _ in range(12))
    return "-".join(code[i:i + 4] for i in range(0, 12, 4))


def backfill_codes(apps, schema_editor):
    """Give documents issued before this change their verification code."""
    CompanyDocument = apps.get_model("documents", "CompanyDocument")
    issued = CompanyDocument.objects.exclude(status="PENDING").filter(
        verification_code__isnull=True
    )
    used = set()
    for pk in list(issued.values_list("pk", flat=True)):
        code = new_code()
        while code in used:
            code = new_code()
        used.add(code)
        # Only this column changes, which the ACTIVE lock trigger allows.
        CompanyDocument.objects.filter(pk=pk).update(verification_code=code)


class Migration(migrations.Migration):

    dependencies = [
        ("documents", "0017_verification_code"),
    ]

    operations = [
        # Undoing needs no step: reversing 0017 removes the column.
        migrations.RunPython(backfill_codes, migrations.RunPython.noop),
    ]
