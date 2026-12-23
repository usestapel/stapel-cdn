"""``location_stripped_at`` / ``location_strip_attempted_at`` on ``cdn_image``
and ``cdn_file``: what ``cdn_strip_location_metadata`` has judged already.

Expand-only and safe for a rolling deploy: four nullable columns with no
default, so an INSERT from the previous release omits them and gets NULL
("not judged", which the command then visits). On PostgreSQL ``ADD COLUMN``
without a default rewrites no table; it takes ``ACCESS EXCLUSIVE`` on the two
tables for the length of this migration (a catalogue change, milliseconds),
but it queues behind any transaction already using them, and everything else
queues behind it. Run it with a ``lock_timeout`` on a busy database. The
indexes are in 0014, outside a transaction.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("cdn", "0012_image_source_metadata"),
    ]

    operations = [
        migrations.AddField(
            model_name="image",
            name="location_stripped_at",
            field=models.DateTimeField(
                blank=True,
                editable=False,
                help_text="When the stored original was known metadata-free; null = not judged yet",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="image",
            name="location_strip_attempted_at",
            field=models.DateTimeField(
                blank=True,
                editable=False,
                help_text="When cdn_strip_location_metadata last started on this row",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="file",
            name="location_stripped_at",
            field=models.DateTimeField(
                blank=True,
                editable=False,
                help_text="When the stored original was known metadata-free; null = not judged yet",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="file",
            name="location_strip_attempted_at",
            field=models.DateTimeField(
                blank=True,
                editable=False,
                help_text="When cdn_strip_location_metadata last started on this row",
                null=True,
            ),
        ),
    ]
