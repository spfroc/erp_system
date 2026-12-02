from django.db import migrations, models

from apps.data_store.nav_defaults import (
    DEFAULT_NAV_CATEGORIES,
    DEFAULT_NAV_ITEMS,
    nav_category_defaults,
    nav_menu_item_defaults,
)

ADMIN_TOOL_PERMS = ("adminTool.view", "violationScreen.run")
MENU_IDS = ("nav-item-adminTools",)
CATEGORY_IDS = ("nav-cat-tools",)
TARGET_ROLE_NAMES = {"老板/管理员", "生产管理员", "开发", "开发运维", "平台运营"}
TARGET_ROLE_IDS = {"role-admin", "role-production-admin", "role-developer", "role-platform"}


def grant_admin_tool_permissions(apps, schema_editor):
    RoleRecord = apps.get_model("data_store", "RoleRecord")
    for role in RoleRecord.objects.filter(is_deleted=False):
        data = dict(role.data or {})
        name = str(data.get("name") or role.name or "")
        role_id = str(role.id or "")
        if name not in TARGET_ROLE_NAMES and role_id not in TARGET_ROLE_IDS:
            continue
        permissions = list(data.get("permissions") or [])
        changed = False
        for key in ADMIN_TOOL_PERMS:
            if key not in permissions:
                permissions.append(key)
                changed = True
        if not changed:
            continue
        data["permissions"] = permissions
        data.setdefault("id", role_id)
        data.setdefault("name", name)
        role.data = data
        role.name = name or role.name
        role.save(update_fields=["data", "name", "updated_at"])


def install_admin_tool_nav(apps, schema_editor):
    NavCategoryRecord = apps.get_model("data_store", "NavCategoryRecord")
    NavMenuItemRecord = apps.get_model("data_store", "NavMenuItemRecord")
    categories = {row["id"]: row for row in DEFAULT_NAV_CATEGORIES}
    for cat_id in CATEGORY_IDS:
        item = categories.get(cat_id)
        if not item:
            continue
        defaults = nav_category_defaults(item)
        NavCategoryRecord.objects.update_or_create(
            id=item["id"],
            defaults={**defaults, "is_deleted": False, "deleted_at": None, "deleted_by": ""},
        )
    rows = {row["id"]: row for row in DEFAULT_NAV_ITEMS}
    for menu_id in MENU_IDS:
        item = rows.get(menu_id)
        if not item:
            continue
        defaults = nav_menu_item_defaults(item)
        NavMenuItemRecord.objects.update_or_create(
            id=item["id"],
            defaults={**defaults, "is_deleted": False, "deleted_at": None, "deleted_by": ""},
        )


def reverse_admin_tool(apps, schema_editor):
    NavMenuItemRecord = apps.get_model("data_store", "NavMenuItemRecord")
    NavCategoryRecord = apps.get_model("data_store", "NavCategoryRecord")
    NavMenuItemRecord.objects.filter(id__in=MENU_IDS).update(is_deleted=True)
    NavCategoryRecord.objects.filter(id__in=CATEGORY_IDS).update(is_deleted=True)


class Migration(migrations.Migration):
    dependencies = [
        ("data_store", "0048_portal_project_watch"),
    ]

    operations = [
        migrations.CreateModel(
            name="AdminToolJob",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("tool_key", models.CharField(db_index=True, max_length=64)),
                ("status", models.CharField(db_index=True, default="pending", max_length=16)),
                ("created_by", models.CharField(blank=True, default="", max_length=100)),
                ("created_by_user_id", models.CharField(blank=True, db_index=True, default="", max_length=64)),
                ("input_name", models.CharField(blank=True, default="", max_length=255)),
                ("input_file", models.FileField(blank=True, upload_to="admin_tools/input/%Y/%m/")),
                ("result_name", models.CharField(blank=True, default="", max_length=255)),
                ("result_file", models.FileField(blank=True, upload_to="admin_tools/result/%Y/%m/")),
                ("stats_json", models.JSONField(blank=True, default=dict)),
                ("error_message", models.TextField(blank=True, default="")),
                ("celery_task_id", models.CharField(blank=True, default="", max_length=64)),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("started_at", models.DateTimeField(blank=True, null=True)),
                ("finished_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "db_table": "admin_tool_job",
                "ordering": ["-id"],
            },
        ),
        migrations.RunPython(grant_admin_tool_permissions, reverse_admin_tool),
        migrations.RunPython(install_admin_tool_nav, migrations.RunPython.noop),
    ]
