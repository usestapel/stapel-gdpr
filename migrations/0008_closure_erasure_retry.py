"""``AccountClosureRequest.erasure_*`` — persisted retry state of an erasure,
and ``issuer_unconfirmed``, null on every existing row.

Purely additive (expand-only): six columns, no backfill. The NOT NULL ones
carry a database default, so a pod on the previous release that inserts a
row without them still succeeds. Rows already in ``deleting`` get zero
attempts and no next-attempt time. The worker reads that as due once their
erasure request is an hour old: until then 0.9.6 may still be running it.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('gdpr', '0007_export_cleanup_pending'),
    ]

    operations = [
        migrations.AddField(
            model_name='accountclosurerequest',
            name='erasure_attempts',
            field=models.PositiveIntegerField(db_default=0, default=0),
        ),
        migrations.AddField(
            model_name='accountclosurerequest',
            name='erasure_next_attempt_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='accountclosurerequest',
            name='erasure_claim',
            field=models.CharField(blank=True, db_default='', default='', max_length=36),
        ),
        migrations.AddField(
            model_name='accountclosurerequest',
            name='erasure_last_error',
            field=models.CharField(blank=True, db_default='', default='', max_length=255),
        ),
        migrations.AddField(
            model_name='accountclosurerequest',
            name='erasure_stuck_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='accountclosurerequest',
            name='issuer_unconfirmed',
            field=models.BooleanField(blank=True, null=True),
        ),
    ]
