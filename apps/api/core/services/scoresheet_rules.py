"""The retained application and its workers read the same activation receipt."""

from django.db.migrations.recorder import MigrationRecorder


def scoresheet_rules_active() -> bool:
    return MigrationRecorder.Migration.objects.filter(
        app="core", name="0052_activate_scoresheet_rules"
    ).exists()
