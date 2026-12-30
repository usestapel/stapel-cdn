"""``declared_claims``, ``owner_released_at`` and ``old_name`` on the four media
tables.

Expand-only and safe for a rolling deploy: nullable columns without a default,
so an INSERT from the previous release omits them and gets NULL ("no claim
declared an owner"), which is also right for every existing row. On PostgreSQL
no table is rewritten and no index is built; the migration takes ``ACCESS
EXCLUSIVE`` on the four tables for a catalogue change, but it queues behind any
transaction already using them, and everything else queues behind it. Run it
with a ``lock_timeout`` on a busy database.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("cdn", "0017_storage_identity"),
    ]

    operations = [
        migrations.AddField(
            model_name="audio",
            name="declared_claims",
            field=models.JSONField(
                blank=True, editable=False, null=True,
                help_text="Claims that declared an owner: whether it is the uploader of this row",
            ),
        ),
        migrations.AddField(
            model_name="audio",
            name="owner_released_at",
            field=models.DateTimeField(
                blank=True, editable=False, null=True,
                help_text="When the uploader's own claim was the last to be released; null = not so",
            ),
        ),
        migrations.AddField(
            model_name="audio",
            name="old_name",
            field=models.CharField(
                blank=True, editable=False, max_length=500, null=True,
                help_text="Stored name of a person who is gone, still to be deleted; null = none",
            ),
        ),
        migrations.AddField(
            model_name="file",
            name="declared_claims",
            field=models.JSONField(
                blank=True, editable=False, null=True,
                help_text="Claims that declared an owner: whether it is the uploader of this row",
            ),
        ),
        migrations.AddField(
            model_name="file",
            name="owner_released_at",
            field=models.DateTimeField(
                blank=True, editable=False, null=True,
                help_text="When the uploader's own claim was the last to be released; null = not so",
            ),
        ),
        migrations.AddField(
            model_name="file",
            name="old_name",
            field=models.CharField(
                blank=True, editable=False, max_length=500, null=True,
                help_text="Stored name of a person who is gone, still to be deleted; null = none",
            ),
        ),
        migrations.AddField(
            model_name="image",
            name="declared_claims",
            field=models.JSONField(
                blank=True, editable=False, null=True,
                help_text="Claims that declared an owner: whether it is the uploader of this row",
            ),
        ),
        migrations.AddField(
            model_name="image",
            name="owner_released_at",
            field=models.DateTimeField(
                blank=True, editable=False, null=True,
                help_text="When the uploader's own claim was the last to be released; null = not so",
            ),
        ),
        migrations.AddField(
            model_name="image",
            name="old_name",
            field=models.CharField(
                blank=True, editable=False, max_length=500, null=True,
                help_text="Stored name of a person who is gone, still to be deleted; null = none",
            ),
        ),
        migrations.AddField(
            model_name="video",
            name="declared_claims",
            field=models.JSONField(
                blank=True, editable=False, null=True,
                help_text="Claims that declared an owner: whether it is the uploader of this row",
            ),
        ),
        migrations.AddField(
            model_name="video",
            name="owner_released_at",
            field=models.DateTimeField(
                blank=True, editable=False, null=True,
                help_text="When the uploader's own claim was the last to be released; null = not so",
            ),
        ),
        migrations.AddField(
            model_name="video",
            name="old_name",
            field=models.CharField(
                blank=True, editable=False, max_length=500, null=True,
                help_text="Stored name of a person who is gone, still to be deleted; null = none",
            ),
        ),
    ]
