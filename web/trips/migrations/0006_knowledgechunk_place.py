from django.db import migrations, models


class Migration(migrations.Migration):
    """Notes are matched by place code. Pieces stored before this have none: run ingest_notes again."""

    dependencies = [("trips", "0005_knowledgechunk")]

    operations = [
        migrations.RemoveField(model_name="knowledgechunk", name="city_key"),
        migrations.AddField(
            model_name="knowledgechunk",
            name="state",
            field=models.CharField(blank=True, default="", max_length=80),
        ),
        migrations.AddField(
            model_name="knowledgechunk",
            name="place_code",
            field=models.CharField(blank=True, db_index=True, default="", max_length=20),
        ),
    ]
