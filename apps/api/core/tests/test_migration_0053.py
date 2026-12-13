import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("restore_migration_leaf_nodes"),
]


def test_mailbox_transition_keeps_history_and_accepts_only_both_association_addresses():
    old = ("core", "0052_activate_scoresheet_rules")
    new = ("core", "0053_public_mailbox_transition")
    executor = MigrationExecutor(connection)
    executor.migrate([old])
    legacy = executor.loader.project_state([old]).apps.get_model("core", "EmailOutbox")
    old_address = "pkubaoutward@163.com"
    history = legacy.objects.create(event_key="old", recipient=old_address, status="SENT")
    executor = MigrationExecutor(connection)
    executor.migrate([new])
    current = executor.loader.project_state([new]).apps.get_model("core", "EmailOutbox")
    preserved = current.objects.get(id=history.id)
    assert (preserved.recipient, preserved.status) == (old_address, "SENT")
    legacy.objects.create(event_key="retained", recipient=old_address)
    current.objects.create(event_key="new", recipient="pkubaoutward@126.com")
    with pytest.raises(IntegrityError), transaction.atomic():
        current.objects.create(event_key="other", recipient="unrelated@example.org")
    assert current.objects.count() == 3
