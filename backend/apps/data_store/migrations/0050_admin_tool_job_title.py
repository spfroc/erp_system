from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("data_store", "0049_admin_tool_jobs"),
    ]

    operations = [
        migrations.AddField(
            model_name="admintooljob",
            name="title",
            field=models.CharField(blank=True, default="", max_length=120),
        ),
    ]
