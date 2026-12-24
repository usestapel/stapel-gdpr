"""``MirrorReceipt`` — one row per service that confirmed erasing its copy of
the user row; ``MirrorHold`` — an erasure held open for a service that no data
owner stands for; when and under which inventory a data owner answered.

Expand-only: two new tables, two columns and a wider ``owner`` on
``DataOwnerHealth``, no backfill. The NOT NULL column carries a database
default, so a pod on the previous release that inserts a row without it still
succeeds. Reversing drops the tables with their rows, and the health rows whose
owner name does not fit the old column; the next probe writes health rows again.
"""

import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models
from django.db.models.functions import Length


def drop_long_owner_names(apps, schema_editor):
    apps.get_model('gdpr', 'DataOwnerHealth').objects.using(
        schema_editor.connection.alias,
    ).annotate(length=Length('owner')).filter(length__gt=50).delete()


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
                ('request', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='mirror_receipts', to='gdpr.erasurerequest')),
            ],
            options={
                'ordering': ['owner', 'service'],
                'unique_together': {('request', 'owner', 'service')},
            },
        ),
        migrations.CreateModel(
            name='MirrorHold',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('service', models.CharField(blank=True, default='', max_length=128)),
                ('reason', models.CharField(choices=[('listed', 'Listed in IDENTITY_MIRRORS'), ('registered', 'Registered in this process'), ('alive', 'Answered the owner probe'), ('receipt', 'Sent a receipt')], max_length=20)),
                ('registry_version', models.CharField(blank=True, default='', max_length=64)),
                ('held_at', models.DateTimeField(default=django.utils.timezone.now)),
                ('request', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='mirror_holds', to='gdpr.erasurerequest')),
            ],
            options={
                'ordering': ['service'],
                'unique_together': {('request', 'service')},
            },
        ),
        migrations.AddField(
            model_name='dataownerhealth',
            name='first_alive_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='dataownerhealth',
            name='registry_version',
            field=models.CharField(blank=True, db_default='', default='', max_length=64),
        ),
        migrations.AlterField(
            model_name='dataownerhealth',
            name='owner',
            field=models.CharField(max_length=128, unique=True),
        ),
        migrations.RunPython(migrations.RunPython.noop, drop_long_owner_names),
    ]
