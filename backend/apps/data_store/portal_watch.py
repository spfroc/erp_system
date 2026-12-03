"""门户商机关注：按项目聚合公告时间线。"""

from __future__ import annotations

from typing import Any

from django.db.models import Q
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from .notice_inbox_models import PortalProjectWatch
from .notice_models import NoticeParsed, NoticeRaw
from .notice_site_config import site_label as mapped_site_label
from .notice_views import (
    SITE_LABELS,
    _auction_no,
    _is_usable_project_code,
    _normalize_project_code,
    _plain_text,
    _project_code_lookup_values,
    _project_code_of,
    _related_from_raws,
    _resolve_region,
)
from .portal import account_site_scope, public_account, require_portal


def resolve_watch_project(raw: NoticeRaw, parsed: NoticeParsed | None) -> dict[str, str]:
    """从公告解析关注键：京东竞价单 > 项目编号 > 单条公告。"""
    title = _plain_text((parsed.notice_title if parsed and parsed.notice_title else None) or raw.title) or ""
    project_name = _plain_text(parsed.project_name if parsed else None) or title
    buyer_name = _plain_text(parsed.buyer_name if parsed else None) or ""
    region_name = _resolve_region(raw, parsed) or ""
    auction = _auction_no(raw.site_id, raw.notice_key)
    if auction and _is_usable_project_code(auction):
        return {
            "siteId": raw.site_id or "",
            "projectKey": f"auction:{auction}",
            "projectCode": auction,
            "projectName": project_name,
            "buyerName": buyer_name,
            "regionName": region_name,
        }
    code = _project_code_of(parsed)
    if code:
        raw_code = (parsed.project_code or "").strip() if parsed else ""
        display_code = raw_code if _is_usable_project_code(raw_code) else code
        return {
            "siteId": raw.site_id or "",
            "projectKey": f"code:{code}",
            "projectCode": display_code,
            "projectName": project_name,
            "buyerName": buyer_name,
            "regionName": region_name,
        }
    return {
        "siteId": raw.site_id or "",
        "projectKey": f"notice:{raw.id}",
        "projectCode": "",
        "projectName": project_name or title or f"公告#{raw.id}",
        "buyerName": buyer_name,
        "regionName": region_name,
    }


def watch_project_key_of_item(item: dict[str, Any]) -> str:
    """列表项快速生成 projectKey（与 resolve_watch_project 规则一致）。"""
    site_id = str(item.get("siteId") or "").strip()
    notice_key = str(item.get("noticeKey") or "").strip()
    auction = _auction_no(site_id, notice_key)
    if auction and _is_usable_project_code(auction):
        return f"auction:{auction}"
    code = str(item.get("projectCode") or "").strip()
    if code:
        normalized = _normalize_project_code(code) or code
        if _is_usable_project_code(normalized):
            return f"code:{normalized}"
    notice_id = int(item.get("id") or 0)
    return f"notice:{notice_id}" if notice_id else ""


def _heal_bad_code_watch(row: PortalProjectWatch) -> PortalProjectWatch:
    """历史脏数据：project_key=code:（建议书编号）： 等，降级为单条公告关注。"""
    key = row.project_key or ""
    if not key.startswith("code:"):
        return row
    code = key[len("code:") :]
    if _is_usable_project_code(code):
        return row
    seed_id = int(row.seed_notice_raw_id or 0)
    if seed_id <= 0:
        return row
    row.project_key = f"notice:{seed_id}"
    row.project_code = ""
    try:
        row.save(update_fields=["project_key", "project_code", "updated_at"])
    except Exception:
        # 唯一键冲突时仅本次按 seed 取数，不阻断时间线
        pass
    return row


def account_watch_key_set(account_id: str) -> set[tuple[str, str]]:
    rows = PortalProjectWatch.objects.filter(customer_account_id=account_id).values_list(
        "site_id", "project_key"
    )
    return {(str(site or ""), str(key or "")) for site, key in rows}


def account_watch_map(account_id: str) -> dict[tuple[str, str], int]:
    rows = PortalProjectWatch.objects.filter(customer_account_id=account_id).values_list(
        "site_id", "project_key", "id"
    )
    return {(str(site or ""), str(key or "")): int(watch_id) for site, key, watch_id in rows}


def enrich_notice_items_with_watch(account_id: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    watch_map = account_watch_map(account_id)
    for item in items:
        key = watch_project_key_of_item(item)
        site_id = str(item.get("siteId") or "")
        item["projectKey"] = key
        watch_id = watch_map.get((site_id, key))
        item["watched"] = bool(watch_id)
        item["watchId"] = watch_id or None
    return items


def _serialize_watch(row: PortalProjectWatch, *, notice_count: int | None = None) -> dict[str, Any]:
    site_id = row.site_id or ""
    return {
        "id": row.id,
        "siteId": site_id,
        "siteLabel": mapped_site_label(site_id) or SITE_LABELS.get(site_id, site_id) or site_id,
        "projectKey": row.project_key,
        "projectCode": row.project_code or "",
        "projectName": row.project_name or "",
        "buyerName": row.buyer_name or "",
        "regionName": row.region_name or "",
        "seedNoticeRawId": row.seed_notice_raw_id or 0,
        "noticeCount": notice_count,
        "createdAt": row.created_at.isoformat(timespec="seconds") if row.created_at else "",
    }


def _load_raws_for_watch(row: PortalProjectWatch) -> list[NoticeRaw]:
    site_id = row.site_id or ""
    key = row.project_key or ""
    if key.startswith("auction:"):
        auction = key[len("auction:") :]
        if not auction or not _is_usable_project_code(auction):
            if row.seed_notice_raw_id:
                raw = NoticeRaw.objects.filter(id=row.seed_notice_raw_id).first()
                return [raw] if raw else []
            return []
        return list(
            NoticeRaw.objects.filter(site_id=site_id, notice_key__startswith=f"{auction}:").order_by("id")[:120]
        )
    if key.startswith("code:"):
        code = key[len("code:") :]
        if not code or not _is_usable_project_code(code):
            if row.seed_notice_raw_id:
                raw = NoticeRaw.objects.filter(id=row.seed_notice_raw_id).first()
                return [raw] if raw else []
            return []
        lookup = _project_code_lookup_values([code])
        if not lookup:
            if row.seed_notice_raw_id:
                raw = NoticeRaw.objects.filter(id=row.seed_notice_raw_id).first()
                return [raw] if raw else []
            return []
        raw_ids = list(
            NoticeParsed.objects.filter(site_id=site_id, project_code__in=lookup).values_list(
                "notice_raw_id", flat=True
            )[:120]
        )
        if not raw_ids and row.seed_notice_raw_id:
            raw_ids = [row.seed_notice_raw_id]
        if not raw_ids:
            return []
        return list(NoticeRaw.objects.filter(id__in=raw_ids))
    if key.startswith("notice:"):
        try:
            rid = int(key[len("notice:") :])
        except (TypeError, ValueError):
            rid = int(row.seed_notice_raw_id or 0)
        if rid <= 0:
            return []
        raw = NoticeRaw.objects.filter(id=rid).first()
        return [raw] if raw else []
    if row.seed_notice_raw_id:
        raw = NoticeRaw.objects.filter(id=row.seed_notice_raw_id).first()
        return [raw] if raw else []
    return []


def load_watch_timeline(row: PortalProjectWatch) -> list[dict[str, Any]]:
    row = _heal_bad_code_watch(row)
    raws = _load_raws_for_watch(row)
    if not raws:
        return []
    return _related_from_raws(raws, exclude_raw_id=None)


@csrf_exempt
@require_http_methods(["GET", "POST"])
def portal_watches(request):
    record, error = require_portal(request, "portal.notice.view")
    if error:
        return error

    if request.method == "GET":
        try:
            page = max(int(request.GET.get("page") or 1), 1)
        except (TypeError, ValueError):
            page = 1
        try:
            page_size = min(max(int(request.GET.get("page_size") or request.GET.get("pageSize") or 20), 1), 50)
        except (TypeError, ValueError):
            page_size = 20
        search = (request.GET.get("search") or "").strip()
        qs = PortalProjectWatch.objects.filter(customer_account_id=record.id).order_by("-created_at", "-id")
        if search:
            qs = qs.filter(
                Q(project_name__icontains=search)
                | Q(project_code__icontains=search)
                | Q(buyer_name__icontains=search)
                | Q(region_name__icontains=search)
            )
        total = qs.count()
        rows = list(qs[(page - 1) * page_size : page * page_size])
        items = []
        for row in rows:
            notices = load_watch_timeline(row)
            items.append(_serialize_watch(row, notice_count=len(notices)))
        return JsonResponse(
            {
                "items": items,
                "total": total,
                "page": page,
                "page_size": page_size,
                "search": search,
            }
        )

    # POST: follow by noticeId
    try:
        import json

        payload = json.loads(request.body.decode("utf-8") or "{}")
    except Exception:
        return JsonResponse({"detail": "请求无效。"}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"detail": "请求无效。"}, status=400)
    try:
        notice_id = int(payload.get("noticeId") or payload.get("notice_id") or 0)
    except (TypeError, ValueError):
        notice_id = 0
    if notice_id <= 0:
        return JsonResponse({"detail": "请指定要关注的公告。"}, status=400)

    account = public_account(record)
    scope = account_site_scope(account)
    raw = NoticeRaw.objects.filter(id=notice_id).first()
    if not raw:
        return JsonResponse({"detail": "公告不存在。"}, status=404)
    if scope is not None and raw.site_id not in scope:
        return JsonResponse({"detail": "无权关注该公告。"}, status=403)
    parsed = NoticeParsed.objects.filter(notice_raw_id=raw.id).first()
    project = resolve_watch_project(raw, parsed)
    row, created = PortalProjectWatch.objects.get_or_create(
        customer_account_id=record.id,
        site_id=project["siteId"],
        project_key=project["projectKey"],
        defaults={
            "project_code": project["projectCode"][:128],
            "project_name": project["projectName"][:512],
            "buyer_name": project["buyerName"][:255],
            "region_name": project["regionName"][:128],
            "seed_notice_raw_id": raw.id,
        },
    )
    if not created:
        # 刷新展示字段，保留最早关注时间
        changed = False
        for field, value, limit in (
            ("project_code", project["projectCode"], 128),
            ("project_name", project["projectName"], 512),
            ("buyer_name", project["buyerName"], 255),
            ("region_name", project["regionName"], 128),
        ):
            text = (value or "")[:limit]
            if text and getattr(row, field) != text:
                setattr(row, field, text)
                changed = True
        if not row.seed_notice_raw_id:
            row.seed_notice_raw_id = raw.id
            changed = True
        if changed:
            row.save()
    notices = load_watch_timeline(row)
    return JsonResponse(
        {
            "ok": True,
            "created": created,
            "data": _serialize_watch(row, notice_count=len(notices)),
        }
    )


@csrf_exempt
@require_http_methods(["GET", "DELETE"])
def portal_watch_detail(request, watch_id: int):
    record, error = require_portal(request, "portal.notice.view")
    if error:
        return error
    row = PortalProjectWatch.objects.filter(id=watch_id, customer_account_id=record.id).first()
    if not row:
        return JsonResponse({"detail": "关注记录不存在。"}, status=404)

    if request.method == "DELETE":
        row.delete()
        return JsonResponse({"ok": True})

    notices = load_watch_timeline(row)
    return JsonResponse(
        {
            "data": _serialize_watch(row, notice_count=len(notices)),
            "items": notices,
        }
    )
