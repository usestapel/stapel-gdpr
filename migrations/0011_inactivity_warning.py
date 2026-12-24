"""``InactivityWarning`` — when the letters before a closure by inactivity went
out, and the newest activity seen.

Expand-only: one new table, no backfill. The previous release does not know it.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('gdpr', '0010_closure_identity_placeholder'),
    ]

    operations = [
        migrations.CreateModel(
            name='InactivityWarning',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('user_id', models.UUIDField(unique=True)),
                ('first_sent_at', models.DateTimeField(blank=True, null=True)),
                ('final_sent_at', models.DateTimeField(blank=True, null=True)),
                ('last_activity_at', models.DateTimeField(blank=True, null=True)),
            ],
        ),
    ]
