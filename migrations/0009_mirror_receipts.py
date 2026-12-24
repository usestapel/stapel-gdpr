"""``MirrorReceipt`` — one row per service that confirmed erasing its copy of
the user row.

Purely additive (expand-only): one new table, no backfill, no change to an
existing one. A pod on the previous release does not use it. Reversing drops
the table and the receipts in it.
"""

import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('gdpr', '0008_closure_erasure_retry'),
    ]

    operations = [
        migrations.CreateModel(
            name='MirrorReceipt',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('owner', models.CharField(max_length=128)),
                ('service', models.CharField(blank=True, default='', max_length=128)),
                ('receipt_id', models.CharField(blank=True, default='', max_length=128)),
                ('received_at', models.DateTimeField(default=django.utils.timezone.now)),
                ('counts', models.JSONField(blank=True, default=dict)),
                ('undeclared', models.BooleanField(default=False)),
                ('request', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='mirror_receipts', to='gdpr.erasurerequest')),
            ],
            options={
                'ordering': ['owner', 'service'],
                'unique_together': {('request', 'owner', 'service')},
            },
        ),
    ]
