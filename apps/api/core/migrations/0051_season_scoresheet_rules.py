from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0050_activate_period_usage_policy")]

    operations = [
        # The database default also covers inserts by the previous application.
        migrations.AddField(
            model_name="season",
            name="scoresheet_rules",
            field=models.CharField(
                max_length=12,
                choices=[("fiba_2024", "FIBA 2024"), ("fiba_2026", "FIBA 2026")],
                default="fiba_2024",
                db_default="fiba_2024",
            ),
        ),
        migrations.AddConstraint(
            model_name="season",
            constraint=models.CheckConstraint(
                condition=models.Q(scoresheet_rules__in=["fiba_2024", "fiba_2026"]),
                name="season_scoresheet_rules_supported",
            ),
        ),
    ]
