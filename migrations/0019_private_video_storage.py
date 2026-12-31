"""State only: the storage of a video's files is named, no SQL runs and no file moves."""
import stapel_cdn.models
import stapel_cdn.storage
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('cdn', '0018_claim_owners'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AlterField(
                    model_name='video',
                    name='original',
                    field=models.FileField(help_text='Original uploaded video', max_length=500, storage=stapel_cdn.storage.VideoStorage(), upload_to=stapel_cdn.models.video_upload_path),
                ),
                migrations.AlterField(
                    model_name='video',
                    name='variant_1080',
                    field=models.FileField(blank=True, help_text='1080px height variant with watermark', null=True, storage=stapel_cdn.storage.VideoStorage(), upload_to=stapel_cdn.models.video_upload_path),
                ),
                migrations.AlterField(
                    model_name='video',
                    name='variant_1440',
                    field=models.FileField(blank=True, help_text='1440px height variant with watermark', null=True, storage=stapel_cdn.storage.VideoStorage(), upload_to=stapel_cdn.models.video_upload_path),
                ),
                migrations.AlterField(
                    model_name='video',
                    name='variant_16',
                    field=models.FileField(blank=True, help_text='16px height variant (no watermark)', null=True, storage=stapel_cdn.storage.VideoStorage(), upload_to=stapel_cdn.models.video_upload_path),
                ),
                migrations.AlterField(
                    model_name='video',
                    name='variant_160',
                    field=models.FileField(blank=True, help_text='160px height variant with watermark', null=True, storage=stapel_cdn.storage.VideoStorage(), upload_to=stapel_cdn.models.video_upload_path),
                ),
                migrations.AlterField(
                    model_name='video',
                    name='variant_2160',
                    field=models.FileField(blank=True, help_text='2160px height variant with watermark', null=True, storage=stapel_cdn.storage.VideoStorage(), upload_to=stapel_cdn.models.video_upload_path),
                ),
                migrations.AlterField(
                    model_name='video',
                    name='variant_240',
                    field=models.FileField(blank=True, help_text='240px height variant with watermark', null=True, storage=stapel_cdn.storage.VideoStorage(), upload_to=stapel_cdn.models.video_upload_path),
                ),
                migrations.AlterField(
                    model_name='video',
                    name='variant_32',
                    field=models.FileField(blank=True, help_text='32px height variant (no watermark)', null=True, storage=stapel_cdn.storage.VideoStorage(), upload_to=stapel_cdn.models.video_upload_path),
                ),
                migrations.AlterField(
                    model_name='video',
                    name='variant_480',
                    field=models.FileField(blank=True, help_text='480px height variant with watermark', null=True, storage=stapel_cdn.storage.VideoStorage(), upload_to=stapel_cdn.models.video_upload_path),
                ),
                migrations.AlterField(
                    model_name='video',
                    name='variant_64',
                    field=models.FileField(blank=True, help_text='64px height variant (no watermark)', null=True, storage=stapel_cdn.storage.VideoStorage(), upload_to=stapel_cdn.models.video_upload_path),
                ),
                migrations.AlterField(
                    model_name='video',
                    name='variant_720',
                    field=models.FileField(blank=True, help_text='720px height variant with watermark', null=True, storage=stapel_cdn.storage.VideoStorage(), upload_to=stapel_cdn.models.video_upload_path),
                ),
            ],
        ),
    ]
