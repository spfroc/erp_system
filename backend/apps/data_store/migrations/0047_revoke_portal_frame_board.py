from django.db import migrations

FRAME_BOARD = "portal.frameBoard.view"
GRANT_IF_HAS = "portal.stats.view"


def _strip_frame_board(perms):
    values = [item for item in (perms or []) if item != FRAME_BOARD]
    return values, values != list(perms or [])


def _grant_frame_board_catalog(perms):
    values = list(perms or [])
    if FRAME_BOARD in values:
        return values, False
    if GRANT_IF_HAS not in values:
        return values, False
    values.append(FRAME_BOARD)
    return values, True


def revoke_portal_frame_board(apps, schema_editor):
    """收回客户侧框采看板授权；管理端目录同步授予已有数据分析权限的角色。"""
    RoleRecord = apps.get_model("data_store", "RoleRecord")
    UserRecord = apps.get_model("data_store", "UserRecord")
    CustomerAccountRecord = apps.get_model("data_store", "CustomerAccountRecord")
    ProductRecord = apps.get_model("data_store", "ProductRecord")

    for role in RoleRecord.objects.filter(is_deleted=False):
        data = dict(role.data or {})
        permissions, changed = _grant_frame_board_catalog(data.get("permissions") or [])
        if not changed:
            continue
        data["permissions"] = permissions
        role.data = data
        role.save(update_fields=["data", "updated_at"])

    for user in UserRecord.objects.filter(is_deleted=False):
        data = dict(user.data or {})
        permissions, changed = _grant_frame_board_catalog(data.get("permissions") or [])
        if not changed:
            continue
        data["permissions"] = permissions
        user.data = data
        user.save(update_fields=["data", "updated_at"])

    for account in CustomerAccountRecord.objects.filter(is_deleted=False):
        data = dict(account.data or {})
        permissions, changed = _strip_frame_board(data.get("permissions") or [])
        if not changed:
            continue
        data["permissions"] = permissions
        account.data = data
        account.save(update_fields=["data", "updated_at"])

    for product in ProductRecord.objects.filter(is_deleted=False):
        data = dict(product.data or {})
        entitlements = data.get("portalEntitlements")
        if not isinstance(entitlements, list):
            continue
        next_entitlements, changed = _strip_frame_board(entitlements)
        if not changed:
            continue
        data["portalEntitlements"] = next_entitlements
        product.data = data
        product.save(update_fields=["data", "updated_at"])


def noop_reverse(apps, schema_editor):
    return None


class Migration(migrations.Migration):
    dependencies = [
        ("data_store", "0046_notice_push_slot"),
    ]

    operations = [
        migrations.RunPython(revoke_portal_frame_board, noop_reverse),
    ]
