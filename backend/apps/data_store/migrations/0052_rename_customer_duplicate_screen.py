from django.db import migrations

OLD_PERM = "violationScreen.run"
NEW_PERM = "customerDuplicateScreen.run"
OLD_TOOL_KEY = "violation_screen"
NEW_TOOL_KEY = "customer_duplicate_screen"


def _swap_permissions(permissions, old, new):
    if old not in permissions and new not in permissions:
        return None
    next_perms = [new if item == old else item for item in permissions]
    seen = set()
    deduped = []
    for item in next_perms:
        if item in seen:
            continue
        seen.add(item)
        deduped.append(item)
    return deduped


def _migrate_permission_holders(apps, old, new):
    for model_name in ("RoleRecord", "UserRecord"):
        Model = apps.get_model("data_store", model_name)
        for row in Model.objects.filter(is_deleted=False):
            data = dict(row.data or {})
            permissions = list(data.get("permissions") or [])
            next_perms = _swap_permissions(permissions, old, new)
            if next_perms is None:
                continue
            data["permissions"] = next_perms
            row.data = data
            row.save(update_fields=["data", "updated_at"])


def forwards(apps, schema_editor):
    AdminToolJob = apps.get_model("data_store", "AdminToolJob")
    AdminToolJob.objects.filter(tool_key=OLD_TOOL_KEY).update(tool_key=NEW_TOOL_KEY)
    _migrate_permission_holders(apps, OLD_PERM, NEW_PERM)


def backwards(apps, schema_editor):
    AdminToolJob = apps.get_model("data_store", "AdminToolJob")
    AdminToolJob.objects.filter(tool_key=NEW_TOOL_KEY).update(tool_key=OLD_TOOL_KEY)
    _migrate_permission_holders(apps, NEW_PERM, OLD_PERM)


class Migration(migrations.Migration):
    dependencies = [
        ("data_store", "0051_admin_tool_job_platform"),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
