from django.db import migrations, models


class Migration(migrations.Migration):
    """Four nullable columns without a default: no rewrite of the table, and a
    process of the previous release goes on writing rows without them. The unique
    index over rows without an uploader gives way to one over the public copies cdn
    makes, of which there are none yet."""

    dependencies = [("cdn", "0019_private_video_storage")]

    operations = [
        migrations.AddField(
            model_name="video",
            name="location_stripped_at",
            field=models.DateTimeField(
                blank=True, editable=False, null=True,
                help_text="When the stored original was written without metadata; null = it was not",
            ),
        ),
        migrations.AddField(
            model_name="video",
            name="claim_visibility",
            field=models.JSONField(
                blank=True, editable=False, null=True,
                help_text="What each claim means for the place of the files; null = they stay where they are",
            ),
        ),
        migrations.AddField(
            model_name="video",
            name="private_claimed_at",
            field=models.DateTimeField(
                blank=True, editable=False, null=True,
                help_text="When a claim first kept this video private; null = none did",
            ),
        ),
        migrations.AddField(
            model_name="video",
            name="public_copy_since",
            field=models.DateTimeField(
                blank=True, editable=False, null=True,
                help_text="When cdn made this row the public copy of the video; null = it is somebody's file",
            ),
        ),
        migrations.RemoveConstraint(model_name="video", name="cdn_video_hash_service_unique"),
        migrations.AddConstraint(
            model_name="video",
            constraint=models.UniqueConstraint(
                condition=models.Q(public_copy_since__isnull=False),
                fields=("file_hash",), name="cdn_video_public_copy_unique",
            ),
        ),
    ]
