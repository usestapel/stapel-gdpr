"""``DataExportRequest.cleanup_*`` — an archive whose deletion is unconfirmed.

Purely additive (expand-only): three columns, no backfill. The NOT NULL ones
carry a database default, so a pod on the previous release that inserts a
row without them still succeeds.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('gdpr', '0006_drop_tombstone_reregistration_hashes'),
    ]

    operations = [
        migrations.AddField(
            model_name='dataexportrequest',
            name='cleanup_pending',
            field=models.BooleanField(db_default=False, default=False),
        ),
        migrations.AddField(
            model_name='dataexportrequest',
            name='cleanup_attempts',
            field=models.PositiveIntegerField(db_default=0, default=0),
        ),
        migrations.AddField(
            model_name='dataexportrequest',
            name='cleanup_next_attempt_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
