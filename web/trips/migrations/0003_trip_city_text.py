from django.db import migrations, models


class Migration(migrations.Migration):
    """Cities can now be any place in India, typed by name, not only a three-letter code."""

    dependencies = [
        ("trips", "0002_trip_stops"),
    ]

    operations = [
        migrations.AlterField(
            model_name="trip",
            name="origin",
            field=models.CharField(max_length=80),
        ),
        migrations.AlterField(
            model_name="trip",
            name="destination",
            field=models.CharField(max_length=80),
        ),
    ]
