from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("requisitions", "0008_production_growth"),
    ]

    operations = [
        migrations.AddField(
            model_name="user",
            name="failed_login_attempts",
            field=models.PositiveSmallIntegerField(
                default=0,
                help_text="Number of consecutive failed sign-in attempts within the active lockout window.",
                verbose_name="Failed login attempts",
            ),
        ),
        migrations.AddField(
            model_name="user",
            name="last_failed_login_at",
            field=models.DateTimeField(
                blank=True,
                null=True,
                verbose_name="Last failed login",
            ),
        ),
        migrations.AddField(
            model_name="user",
            name="locked_until",
            field=models.DateTimeField(
                blank=True,
                db_index=True,
                help_text="Account sign-in is temporarily blocked until this timestamp.",
                null=True,
                verbose_name="Locked until",
            ),
        ),
    ]
