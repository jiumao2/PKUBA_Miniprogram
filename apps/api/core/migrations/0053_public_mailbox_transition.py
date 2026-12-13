from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0052_activate_scoresheet_rules")]

    operations = [
        migrations.RemoveConstraint(
            model_name="emailoutbox",
            name="email_outbox_public_mailbox_only",
        ),
        migrations.AddConstraint(
            model_name="emailoutbox",
            constraint=models.CheckConstraint(
                condition=models.Q(recipient__in=("pkubaoutward@163.com", "pkubaoutward@126.com")),
                name="email_outbox_public_mailbox_only",
            ),
        ),
    ]
