"""Partial indexes over the rows ``cdn_strip_location_metadata`` has not judged.

On PostgreSQL they are built ``CONCURRENTLY``: ``SHARE UPDATE EXCLUSIVE`` on
the table, so reads, uploads and updates continue while it builds; it does wait
for transactions that were already open. That is why this migration is not
atomic. A build that was interrupted leaves an invalid index behind; running
the migration again drops it first and starts over. Other databases get a plain
``CREATE INDEX``.
"""

from django.db import migrations, models


class AddIndexConcurrently(migrations.AddIndex):
    """``AddIndex`` that does not block writes on PostgreSQL.

    ``django.contrib.postgres`` has one, but importing it needs psycopg and it
    refuses every other database.
    """

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor != "postgresql":
            return super().database_forwards(app_label, schema_editor, from_state, to_state)
        model = to_state.apps.get_model(app_label, self.model_name)
        if self.allow_migrate_model(schema_editor.connection.alias, model):
            schema_editor.remove_index(model, self.index, concurrently=True)  # IF EXISTS
            schema_editor.add_index(model, self.index, concurrently=True)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor != "postgresql":
            return super().database_backwards(app_label, schema_editor, from_state, to_state)
        model = from_state.apps.get_model(app_label, self.model_name)
        if self.allow_migrate_model(schema_editor.connection.alias, model):
            schema_editor.remove_index(model, self.index, concurrently=True)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("cdn", "0013_location_strip_marks"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="image",
            index=models.Index(
                condition=models.Q(("location_stripped_at__isnull", True)),
                fields=["id"],
                name="cdn_image_unstripped",
            ),
        ),
        AddIndexConcurrently(
            model_name="file",
            index=models.Index(
                condition=models.Q(("location_stripped_at__isnull", True)),
                fields=["id"],
                name="cdn_file_unstripped",
            ),
        ),
    ]
