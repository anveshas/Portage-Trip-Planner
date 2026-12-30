from django.db import migrations, models

import trips.knowledge.fields


def create_extension(apps, schema_editor):
    """pgvector, on PostgreSQL only. The server must have it installed."""
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute("CREATE EXTENSION IF NOT EXISTS vector")


class Migration(migrations.Migration):

    dependencies = [("trips", "0004_agentrequest")]

    operations = [
        migrations.RunPython(create_extension, migrations.RunPython.noop),
        migrations.CreateModel(
            name="KnowledgeChunk",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("city", models.CharField(max_length=80)),
                ("city_key", models.CharField(db_index=True, max_length=80)),
                ("heading", models.CharField(max_length=200)),
                ("text", models.TextField()),
                ("title", models.CharField(max_length=200)),
                ("url", models.URLField(max_length=500)),
                ("license", models.CharField(max_length=80)),
                ("license_url", models.URLField(blank=True, default="", max_length=500)),
                ("revision", models.CharField(blank=True, default="", max_length=40)),
                ("revision_date", models.CharField(blank=True, default="", max_length=10)),
                ("retrieved", models.CharField(blank=True, default="", max_length=10)),
                ("content_hash", models.CharField(max_length=64)),
                ("embedding_model", models.CharField(max_length=120)),
                ("embedding", trips.knowledge.fields.VectorField()),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("embedding_model", "content_hash"), name="one_chunk_per_model_and_content"
                    )
                ]
            },
        ),
    ]
