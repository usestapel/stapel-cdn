"""``Image.source_metadata`` / ``Image.reencode_report`` and the permission
that gates viewing the former.

Expand-only and safe for a rolling deploy: two nullable columns with no
default (an INSERT from the previous release omits them and gets NULL), and a
Meta permission (a row in ``auth_permission`` written by ``post_migrate``).
Nothing existing is rewritten.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("cdn", "0011_image_site_key"),
    ]

    operations = [
        migrations.AddField(
            model_name="image",
            name="source_metadata",
            field=models.JSONField(
                blank=True,
                editable=False,
                help_text="Original upload metadata (EXIF/GPS/XMP/IPTC); admin only, never served",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="image",
            name="reencode_report",
            field=models.JSONField(
                blank=True,
                editable=False,
                help_text="Re-encode of the original: source/stored size, quality, attempts",
                null=True,
            ),
        ),
        migrations.AlterModelOptions(
            name="image",
            options={
                "ordering": ["-created_at"],
                "permissions": [
                    (
                        "view_image_source_metadata",
                        "Can view the original metadata (EXIF/GPS) of uploaded images",
                    )
                ],
                "verbose_name": "Image",
                "verbose_name_plural": "Images",
            },
        ),
    ]
