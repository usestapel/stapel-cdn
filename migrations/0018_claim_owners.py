"""``declared_claims``, ``owner_released_at`` and ``old_name`` on the four media
tables, and the new table ``cdn_imported_for``.

Expand-only and safe for a rolling deploy: nullable columns without a default,
so an INSERT from the previous release omits them and gets NULL ("no claim
declared an owner"), which is also right for every existing row. The new table has
no foreign keys, so the previous release can go on deleting images and users. On PostgreSQL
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
        migrations.CreateModel(
            name="ImportedFor",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("image_id", models.BigIntegerField(help_text="Primary key of the image")),
                ("account", models.CharField(blank=True, db_index=True, editable=False, max_length=255)),
            ],
            options={
                "db_table": "cdn_imported_for",
                "constraints": [
                    models.UniqueConstraint(fields=("image_id", "account"), name="cdn_imported_for_unique"),
                ],
            },
        ),
    ]
