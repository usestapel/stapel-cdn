"""The id of the storage media files are served from (``stapel_cdn.storage_identity``).

One new, empty table: no media table is touched or locked, and the previous
version neither reads nor writes it.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("cdn", "0016_released_media_indexes"),
    ]

    operations = [
        migrations.CreateModel(
            name="StorageIdentity",
            fields=[
                (
                    "key",
                    models.CharField(
                        help_text="media (MEDIA_ROOT) / default",
                        max_length=16, primary_key=True, serialize=False,
                    ),
                ),
                ("marker", models.CharField(editable=False, max_length=32)),
                (
                    "created_here",
                    models.BooleanField(
                        default=True, editable=False,
                        help_text="Made by this database, not adopted by an operator",
                    ),
                ),
                (
                    "trees",
                    models.JSONField(
                        default=list, editable=False,
                        help_text="Prefixes of the trees that carry the marker; an empty "
                                  "string is the public one",
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={"db_table": "cdn_storage_identity"},
        ),
    ]
