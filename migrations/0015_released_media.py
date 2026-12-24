"""``released_at``, ``deleting_since`` and ``uncollectable_since`` on the four
media tables, and the tables of an erasure
that waits for a commit or for a reference to be released (``stapel_cdn.marks``).

Expand-only and safe for a rolling deploy: nullable columns without a default,
so an INSERT from the previous release omits them and gets NULL ("held, or
never claimed" and "not being deleted"). On PostgreSQL no table is
rewritten; the migration takes ``ACCESS EXCLUSIVE`` on the four tables for a
catalogue change (milliseconds), but it queues behind any transaction already
using them, and everything else queues behind it. Run it with a
``lock_timeout`` on a busy database. The indexes are in 0016, outside a
transaction.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("cdn", "0014_location_strip_queue_indexes"),
    ]

    operations = [
        migrations.CreateModel(
            name="ErasedUpload",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("kind", models.CharField(help_text="image / video / file / audio", max_length=10)),
                ("object_id", models.BigIntegerField(help_text="Primary key of the media row")),
                (
                    "subject",
                    models.CharField(
                        db_index=True,
                        help_text="Name of the erased subject, salted (ErasureSalt)",
                        max_length=64,
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={
                "db_table": "cdn_erased_upload",
                "constraints": [
                    models.UniqueConstraint(
                        fields=("kind", "object_id", "subject"), name="cdn_erased_upload_unique"
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="PendingErasure",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("correlation_id", models.CharField(max_length=255)),
                (
                    "subject",
                    models.CharField(db_index=True, help_text="As in ErasedUpload", max_length=64),
                ),
                ("subject_type", models.CharField(max_length=32)),
                (
                    "subject_key",
                    models.CharField(
                        help_text="The key the request named; the receipt has to repeat it", max_length=255
                    ),
                ),
                (
                    "counts",
                    models.JSONField(default=dict, help_text="What the erasure removed so far"),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={
                "db_table": "cdn_pending_erasure",
                "constraints": [
                    models.UniqueConstraint(
                        fields=("correlation_id", "subject"), name="cdn_pending_erasure_unique"
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="ErasureSalt",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("salt", models.CharField(editable=False, max_length=64)),
            ],
            options={"db_table": "cdn_erasure_salt"},
        ),
        migrations.AddField(
            model_name="audio",
            name="released_at",
            field=models.DateTimeField(
                blank=True,
                editable=False,
                help_text="When the last reference was released; null = held, or never claimed",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="file",
            name="released_at",
            field=models.DateTimeField(
                blank=True,
                editable=False,
                help_text="When the last reference was released; null = held, or never claimed",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="image",
            name="released_at",
            field=models.DateTimeField(
                blank=True,
                editable=False,
                help_text="When the last reference was released; null = held, or never claimed",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="video",
            name="released_at",
            field=models.DateTimeField(
                blank=True,
                editable=False,
                help_text="When the last reference was released; null = held, or never claimed",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="audio",
            name="deleting_since",
            field=models.DateTimeField(
                blank=True,
                editable=False,
                help_text="When the deletion of this object started; a later run finishes it",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="file",
            name="deleting_since",
            field=models.DateTimeField(
                blank=True,
                editable=False,
                help_text="When the deletion of this object started; a later run finishes it",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="image",
            name="deleting_since",
            field=models.DateTimeField(
                blank=True,
                editable=False,
                help_text="When the deletion of this object started; a later run finishes it",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="video",
            name="deleting_since",
            field=models.DateTimeField(
                blank=True,
                editable=False,
                help_text="When the deletion of this object started; a later run finishes it",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="audio",
            name="uncollectable_since",
            field=models.DateTimeField(
                blank=True,
                editable=False,
                help_text="When it was joined with bytes nothing ever claimed; not collected since",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="file",
            name="uncollectable_since",
            field=models.DateTimeField(
                blank=True,
                editable=False,
                help_text="When it was joined with bytes nothing ever claimed; not collected since",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="image",
            name="uncollectable_since",
            field=models.DateTimeField(
                blank=True,
                editable=False,
                help_text="When it was joined with bytes nothing ever claimed; not collected since",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="video",
            name="uncollectable_since",
            field=models.DateTimeField(
                blank=True,
                editable=False,
                help_text="When it was joined with bytes nothing ever claimed; not collected since",
                null=True,
            ),
        ),
    ]
