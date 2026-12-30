from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("documents", "0016_backfill_issued_designs"),
    ]

    operations = [
        # Code printed on issued documents, for checking them without scanning.
        migrations.AddField(
            model_name="companydocument",
            name="verification_code",
            field=models.CharField(
                blank=True, editable=False, max_length=14, null=True, unique=True
            ),
        ),
    ]
