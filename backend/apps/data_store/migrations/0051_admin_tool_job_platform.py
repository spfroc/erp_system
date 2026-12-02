from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("data_store", "0050_admin_tool_job_title"),
    ]

    operations = [
        migrations.AddField(
            model_name="admintooljob",
            name="platform",
            field=models.CharField(blank=True, default="", max_length=64, db_index=True),
        ),
    ]
