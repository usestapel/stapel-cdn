"""``released_at`` on the four media tables, and the two tables of an account
erasure that waits for a reference to be released (``stapel_cdn.marks``).

Expand-only and safe for a rolling deploy: nullable columns without a default,
so an INSERT from the previous release omits them and gets NULL ("held, or
never claimed", which the collector does not touch). On PostgreSQL no table is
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
                        help_text="Pseudonym of the erased account (stapel_core.gdpr.pseudonymize)",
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
                ("correlation_id", models.CharField(max_length=255, unique=True)),
                (
                    "subject",
                    models.CharField(db_index=True, help_text="Pseudonym, as in ErasedUpload", max_length=64),
                ),
                ("subject_type", models.CharField(max_length=32)),
                (
                    "subject_key",
                    models.CharField(
                        help_text="The key the request named; the receipt has to repeat it", max_length=255
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={"db_table": "cdn_pending_erasure"},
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
    ]
