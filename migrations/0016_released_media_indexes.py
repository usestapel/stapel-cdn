"""Partial indexes over the released rows, the queue of ``collect_released``.

Empty right after the upgrade: no row has ``released_at`` yet. On PostgreSQL
they are built ``CONCURRENTLY`` (each build still reads its table once), so
reads, uploads and updates continue; a build waits for transactions that were
already open. That is why this migration is not atomic. Interrupted anywhere,
it runs again from the start: an index left behind, valid or not, is dropped
first. Other databases get a plain ``CREATE INDEX``.
"""

from django.db import migrations, models


def _index_exists(schema_editor, model, name) -> bool:
    connection = schema_editor.connection
    with connection.cursor() as cursor:
        return name in connection.introspection.get_constraints(cursor, model._meta.db_table)


class AddIndexConcurrently(migrations.AddIndex):
    """``AddIndex`` that does not block writes on PostgreSQL, and that can run
    again on any database after stopping halfway.

    ``django.contrib.postgres`` has one, but importing it needs psycopg and it
    refuses every other database.
    """

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        model = to_state.apps.get_model(app_label, self.model_name)
        if not self.allow_migrate_model(schema_editor.connection.alias, model):
            return
        if schema_editor.connection.vendor == "postgresql":
            schema_editor.remove_index(model, self.index, concurrently=True)  # IF EXISTS
            schema_editor.add_index(model, self.index, concurrently=True)
            return
        if schema_editor.collect_sql or not _index_exists(schema_editor, model, self.index.name):
            schema_editor.add_index(model, self.index)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor != "postgresql":
            return super().database_backwards(app_label, schema_editor, from_state, to_state)
        model = from_state.apps.get_model(app_label, self.model_name)
        if self.allow_migrate_model(schema_editor.connection.alias, model):
            schema_editor.remove_index(model, self.index, concurrently=True)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("cdn", "0015_released_media"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="audio",
            index=models.Index(
                condition=models.Q(("released_at__isnull", False)),
                fields=["unreferenced_since"],
                name="cdn_audio_released",
            ),
        ),
        AddIndexConcurrently(
            model_name="file",
            index=models.Index(
                condition=models.Q(("released_at__isnull", False)),
                fields=["unreferenced_since"],
                name="cdn_file_released",
            ),
        ),
        AddIndexConcurrently(
            model_name="image",
            index=models.Index(
                condition=models.Q(("released_at__isnull", False)),
                fields=["unreferenced_since"],
                name="cdn_image_released",
            ),
        ),
        AddIndexConcurrently(
            model_name="video",
            index=models.Index(
                condition=models.Q(("released_at__isnull", False)),
                fields=["unreferenced_since"],
                name="cdn_video_released",
            ),
        ),
    ]
