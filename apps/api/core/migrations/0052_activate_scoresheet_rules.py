from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0051_season_scoresheet_rules")]

    operations = [
        migrations.AlterField(
            model_name="season",
            name="scoresheet_rules",
            field=models.CharField(
                max_length=12,
                choices=[("fiba_2024", "FIBA 2024"), ("fiba_2026", "FIBA 2026")],
                default="fiba_2026",
                db_default="fiba_2026",
            ),
        ),
    ]
