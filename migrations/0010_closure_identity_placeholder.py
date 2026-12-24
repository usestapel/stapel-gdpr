"""``AccountClosureRequest.identity_placeholder`` — what the erasure left in the
identifying fields of the user row, as keyed hashes.

Expand-only: one nullable column without a default, no backfill.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('gdpr', '0009_mirror_receipts'),
    ]

    operations = [
        migrations.AddField(
            model_name='accountclosurerequest',
            name='identity_placeholder',
            field=models.JSONField(blank=True, null=True),
        ),
    ]
