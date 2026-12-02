from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("data_store", "0047_revoke_portal_frame_board"),
    ]

    operations = [
        migrations.CreateModel(
            name="PortalProjectWatch",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("customer_account_id", models.CharField(db_index=True, max_length=64)),
                ("site_id", models.CharField(blank=True, default="", max_length=64)),
                ("project_key", models.CharField(db_index=True, max_length=128)),
                ("project_code", models.CharField(blank=True, default="", max_length=128)),
                ("project_name", models.CharField(blank=True, default="", max_length=512)),
                ("buyer_name", models.CharField(blank=True, default="", max_length=255)),
                ("region_name", models.CharField(blank=True, default="", max_length=128)),
                ("seed_notice_raw_id", models.BigIntegerField(default=0)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "db_table": "portal_project_watch",
            },
        ),
        migrations.AddConstraint(
            model_name="portalprojectwatch",
            constraint=models.UniqueConstraint(
                fields=("customer_account_id", "site_id", "project_key"),
                name="uniq_pwatch_acct_site_key",
            ),
        ),
        migrations.AddIndex(
            model_name="portalprojectwatch",
            index=models.Index(fields=["customer_account_id", "-created_at"], name="pwatch_acct_created_idx"),
        ),
    ]
