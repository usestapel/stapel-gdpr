"""``DataExportRequest.cleanup_*`` — an archive whose deletion is unconfirmed.

Purely additive (expand-only): three columns with defaults, no backfill.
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
            field=models.BooleanField(db_index=True, default=False),
        ),
        migrations.AddField(
            model_name='dataexportrequest',
            name='cleanup_attempts',
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name='dataexportrequest',
            name='cleanup_next_attempt_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
